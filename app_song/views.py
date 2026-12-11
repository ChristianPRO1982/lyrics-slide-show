from django.conf import settings
import logging
import re
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from django.contrib import messages
from django.core.paginator import EmptyPage, Paginator
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.db.models import Count
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from app_group.services import get_member_id_from_user, get_selected_group_state
from app_main.lyrics import (
    build_lyrics_page_context,
    build_lyrics_song_entry,
    build_request_share_url,
)
from app_main.seo import (
    SONGS_DESCRIPTION,
    build_song_meta_description,
    canonical_reverse,
    seo_context,
)
from app_member.services import get_site_params_for_language

from .genre_labels import normalize_genre_group_display_name
from .models import (
    Song,
    SongArtist,
    SongBand,
    SongFavorite,
    SongGenre,
    SongLink,
    SongLinkType,
    SongMessage,
    SongSlideDisplayMode,
    SongStatus,
    Verse,
    VersePrefix,
)
from .rendering import (
    ChorusRenderMode,
    SongRenderSettings,
    build_song_full_title,
    build_song_full_title_with_tags,
    build_song_text_artifacts,
    render_song_blocks,
    render_song_popup_plain_text,
    render_song_text,
    normalize_lyrics_linebreaks,
)
from .search import (
    TEXT_MODE_FULL_CHORUS,
    TEXT_MODE_SINGLE_CHORUS,
    SongSearchParams,
    SongReferenceOptions,
    build_active_song_search_reference_tags,
    build_song_search_reference_add_url,
    get_active_song_search,
    get_reference_options,
    load_member_song_search,
    search_songs,
    search_songs_to_moderate,
)
from .tag_emojis import with_artist_emoji, with_band_emoji, with_music_emoji

metadata_logger = logging.getLogger("app_song.metadata")


SONG_DESCRIPTION_SUMMARY_LENGTH = 180
SONG_PAGE_SUMMARY_MAX_LENGTH = 100
SONG_CATALOGUE_PAGE_SIZE = 50
MAX_SONG_COPIES = 10
DEFAULT_VERSE_MAX_LINES = 10
DEFAULT_VERSE_MAX_CHARS = 50
BLOCK_FIELD_PATTERN = re.compile(r"^blocks\[(?P<row>[^\]]+)\]\[(?P<field>[a-z_]+)\]$")
GENRE_ROW_FIELD_PATTERN = re.compile(
    r"^rows\[(?P<genre_id>\d+)\]\[(?P<field>group|name|delete)\]$"
)
NAME_ROW_FIELD_PATTERN = re.compile(
    r"^rows\[(?P<item_id>\d+)\]\[(?P<field>name|delete)\]$"
)
PREFIX_ROW_FIELD_PATTERN = re.compile(
    r"^rows\[(?P<prefix_id>\d+)\]\[(?P<field>prefix|comment|delete)\]$"
)
MULTISPACE_PATTERN = re.compile(r"[ \t]+")
FRENCH_PUNCTUATION_PATTERN = re.compile(r"(?<=\S)[ \u00A0\u202F]*([!?;:])")
LEGACY_LINK_TYPE_AUDIO_VIDEO = "audio-video"
LINK_DUPLICATE_MARKERS = (
    "①",
    "②",
    "③",
    "④",
    "⑤",
    "⑥",
    "⑦",
    "⑧",
    "⑨",
    "⑩",
    "⑪",
    "⑫",
    "⑬",
    "⑭",
    "⑮",
    "⑯",
    "⑰",
    "⑱",
    "⑲",
    "⑳",
)
MULTIPART_PUBLIC_SUFFIXES = {
    "ac.uk",
    "co.jp",
    "co.uk",
    "com.au",
    "com.br",
    "com.mx",
    "com.tr",
    "com.tw",
    "gov.uk",
    "net.au",
    "org.au",
    "org.uk",
}


@dataclass
class ParsedSongBlock:
    row_key: str
    block_id: int | None
    position: int
    block_type: str
    text: str
    prefix: str
    followed: bool
    not_c_num: bool
    delete: bool
    chorus: bool = False
    chorus_like: bool = False
    num: int = 0
    display_num: int = 0


def _is_authenticated(user) -> bool:
    return bool(getattr(user, "is_authenticated", False))


def _is_moderator(user) -> bool:
    return bool(_is_authenticated(user) and getattr(user, "is_moderator", False))


def _can_edit_song(user, song: Song) -> bool:
    if not _is_authenticated(user):
        return False
    return (not song.is_validated) or _is_moderator(user)


def _can_read_song(user, song: Song) -> bool:
    return _is_authenticated(user) or not song.licensed


def _can_report_message(user, song: Song) -> bool:
    return (
        _is_authenticated(user)
        and _can_read_song(user, song)
        and not _can_edit_song(user, song)
    )


def _can_devalidate_song(user, song: Song) -> bool:
    return bool(_is_moderator(user) and song.status == SongStatus.VALIDATED)


def _song_title_with_validation_marker(song: Song) -> str:
    title = song.title
    if song.subtitle:
        title = f"{title} - {song.subtitle}"
    if song.validation_marker:
        title = f"{title} {song.validation_marker}"
    return title


def _validation_label_for_song(song: Song) -> str:
    if song.status == SongStatus.VALIDATED:
        return _("Chant validé")
    if song.status == SongStatus.VALIDATED_WITH_CONCERN:
        return _("Chant validé avec des messages")
    return _("Chant non validé")


def _get_song_link_type_options() -> tuple[tuple[str, str], ...]:
    return tuple((choice.value, str(choice.label)) for choice in SongLinkType)


def _normalize_song_link_type(value: str | None) -> str:
    normalized = str(value or SongLinkType.SCORE)
    if normalized == LEGACY_LINK_TYPE_AUDIO_VIDEO:
        return SongLinkType.AUDIO
    valid_link_types = {choice.value for choice in SongLinkType}
    if normalized not in valid_link_types:
        return SongLinkType.SCORE
    return normalized


def _extract_song_link_hostname(value: str | None) -> str:
    raw_value = str(value or "").strip()
    if not raw_value:
        return ""

    parsed = urlsplit(raw_value)
    hostname = parsed.hostname or ""
    if hostname:
        return hostname

    if raw_value.startswith("/") or raw_value.startswith("#"):
        return ""

    candidate = raw_value.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if "." not in candidate:
        return ""

    parsed_without_scheme = urlsplit(f"//{raw_value}")
    return parsed_without_scheme.hostname or ""


def _display_root_domain(hostname: str) -> str:
    normalized = hostname.strip().lower().rstrip(".")
    if normalized.startswith("www."):
        normalized = normalized[4:]
    if not normalized:
        return ""

    parts = [part for part in normalized.split(".") if part]
    if len(parts) <= 2:
        return normalized

    suffix = ".".join(parts[-2:])
    if suffix in MULTIPART_PUBLIC_SUFFIXES and len(parts) >= 3:
        return ".".join(parts[-3:])
    return suffix


def _build_song_link_display_label(value: str | None) -> str:
    hostname = _extract_song_link_hostname(value)
    if not hostname:
        return "Lyrics Slide Show"
    return _display_root_domain(hostname) or "Lyrics Slide Show"


def _duplicate_marker(position: int) -> str:
    if 1 <= position <= len(LINK_DUPLICATE_MARKERS):
        return LINK_DUPLICATE_MARKERS[position - 1]
    return str(position)


def _prepare_song_links(links) -> list[SongLink]:
    prepared_links: list[SongLink] = []
    link_items = list(links)
    display_labels = [_build_song_link_display_label(item.link) for item in link_items]
    label_totals: dict[str, int] = {}
    label_positions: dict[str, int] = {}
    for display_label in display_labels:
        label_totals[display_label] = label_totals.get(display_label, 0) + 1

    for item, display_label in zip(link_items, display_labels, strict=False):
        normalized_type = _normalize_song_link_type(item.type)
        label_positions[display_label] = label_positions.get(display_label, 0) + 1
        setattr(item, "display_type", normalized_type)
        setattr(item, "display_label", str(SongLinkType(normalized_type).label))
        setattr(item, "display_href_label", display_label)
        setattr(
            item,
            "display_duplicate_marker",
            _duplicate_marker(label_positions[display_label])
            if label_totals[display_label] > 1
            else "",
        )
        prepared_links.append(item)
    return prepared_links


def _is_song_favorite(song_id: int, member_id: str | None) -> bool:
    return bool(
        member_id
        and SongFavorite.objects.filter(song_id=song_id, member_id=member_id).exists()
    )


def _toggle_song_favorite(song: Song, member_id: str | None) -> None:
    if not member_id:
        raise Http404

    favorites = SongFavorite.objects.filter(song_id=song.song_id, member_id=member_id)
    if favorites.exists():
        favorites.delete()
        return

    try:
        SongFavorite.objects.create(song=song, member_id=member_id)
    except IntegrityError:
        # A concurrent request may have created the relation already.
        pass


def _is_truthy(value: str | None) -> bool:
    return str(value or "").lower() in {"1", "true", "yes", "on"}


def _safe_int(value: str | None, fallback: int) -> int:
    try:
        return int(str(value or "").strip())
    except (TypeError, ValueError):
        return fallback


def _apply_french_spacing(value: str) -> str:
    return FRENCH_PUNCTUATION_PATTERN.sub("\u00a0\\1", value)


def _normalize_inline_text(value: str | None) -> str:
    normalized = normalize_lyrics_linebreaks(value).replace("\n", " ")
    normalized = MULTISPACE_PATTERN.sub(" ", normalized).strip()
    if not normalized:
        return ""
    return _apply_french_spacing(normalized)


def _normalize_multiline_text(value: str | None) -> str:
    normalized = normalize_lyrics_linebreaks(value)
    raw_lines = normalized.split("\n")
    clean_lines: list[str] = []

    for line in raw_lines:
        stripped = str(line).strip()
        if not stripped:
            clean_lines.append("")
            continue
        collapsed = MULTISPACE_PATTERN.sub(" ", stripped)
        clean_lines.append(_apply_french_spacing(collapsed))

    while clean_lines and clean_lines[0] == "":
        clean_lines.pop(0)
    while clean_lines and clean_lines[-1] == "":
        clean_lines.pop()

    return "\n".join(clean_lines)


def _extract_block_rows(data) -> dict[str, dict[str, str]]:
    rows: dict[str, dict[str, str]] = {}
    for key, value in data.items():
        match = BLOCK_FIELD_PATTERN.match(key)
        if not match:
            continue
        row_key = match.group("row")
        field_name = match.group("field")
        rows.setdefault(row_key, {})[field_name] = value
    return rows


def _map_block_type(block_type: str) -> tuple[bool, bool]:
    if block_type == "chorus":
        return True, False
    if block_type == "special":
        return False, True
    return False, False


def _parse_song_blocks(post_data) -> list[ParsedSongBlock]:
    rows = _extract_block_rows(post_data)
    blocks: list[ParsedSongBlock] = []

    for row_key, row_data in rows.items():
        block_type = (row_data.get("type") or "verse").strip().lower()
        if block_type not in {"verse", "chorus", "special"}:
            block_type = "verse"
        block_id_raw = (row_data.get("id") or "").strip()
        block_id = _safe_int(block_id_raw, fallback=-1) if block_id_raw else None
        if block_id is not None and block_id <= 0:
            block_id = None

        parsed = ParsedSongBlock(
            row_key=row_key,
            block_id=block_id,
            position=_safe_int(row_data.get("position"), fallback=999999),
            block_type=block_type,
            text=_normalize_multiline_text(row_data.get("text")),
            prefix=_normalize_inline_text(row_data.get("prefix")),
            followed=_is_truthy(row_data.get("followed")),
            not_c_num=_is_truthy(row_data.get("not_c_num")),
            delete=_is_truthy(row_data.get("delete")),
        )

        if (
            parsed.block_id is None
            and not parsed.text
            and not parsed.prefix
            and not parsed.delete
        ):
            continue

        parsed.chorus, parsed.chorus_like = _map_block_type(parsed.block_type)
        if parsed.chorus:
            parsed.followed = False
            parsed.not_c_num = False
            parsed.prefix = ""
            parsed.chorus_like = False
        elif parsed.chorus_like:
            parsed.not_c_num = True
        else:
            parsed.prefix = ""
        blocks.append(parsed)

    blocks.sort(key=lambda item: (item.position, item.row_key))
    return blocks


def _recalculate_song_blocks(blocks: list[ParsedSongBlock]) -> list[ParsedSongBlock]:
    display_number = 0
    for index, block in enumerate(blocks):
        block.num = (index + 1) * 2
        if not block.chorus and not block.chorus_like and not block.not_c_num:
            display_number += 1
        block.display_num = display_number
    return blocks


def _build_blocks_from_song(song: Song) -> list[ParsedSongBlock]:
    blocks: list[ParsedSongBlock] = []
    for verse in song.verses.all().order_by("num", "verse_id"):
        if verse.chorus:
            block_type = "chorus"
        elif verse.chorus_like:
            block_type = "special"
        else:
            block_type = "verse"
        blocks.append(
            ParsedSongBlock(
                row_key=f"existing-{verse.verse_id}",
                block_id=verse.verse_id,
                position=verse.num,
                block_type=block_type,
                text=_normalize_display_linebreaks(verse.text).strip(),
                prefix=(verse.prefix or "").strip(),
                followed=bool(verse.followed),
                not_c_num=bool(verse.notcontinuenumbering),
                delete=False,
                chorus=bool(verse.chorus),
                chorus_like=bool(verse.chorus_like),
                num=verse.num,
                display_num=verse.num_verse,
            )
        )
    return _recalculate_song_blocks(blocks)


def _build_preview_markdown(
    song: Song, blocks: list[ParsedSongBlock], settings: SongRenderSettings
) -> str:
    preview_verses = []
    for block in blocks:
        preview_verses.append(
            Verse(
                verse_id=block.block_id or 0,
                song=song,
                num=block.num,
                num_verse=block.display_num,
                chorus=block.chorus,
                chorus_like=block.chorus_like,
                followed=block.followed,
                notcontinuenumbering=block.not_c_num,
                text=block.text,
                prefix=block.prefix,
            )
        )

    rendered_blocks = render_song_blocks(
        song, ChorusRenderMode.FULL, settings=settings, verses=preview_verses
    )
    lines: list[str] = []
    for rendered_block in rendered_blocks:
        label = str(rendered_block.label or "").strip()
        if label:
            lines.append(f"**{label}**")
        lines.extend(str(rendered_block.text or "").split("\n"))
        lines.append("")

    return "\n".join(lines).strip()


def _normalize_display_linebreaks(value: str | None) -> str:
    return normalize_lyrics_linebreaks(value)


def _split_description_for_display(value: str | None) -> tuple[str, str]:
    normalized = _normalize_display_linebreaks(value).strip()
    if not normalized:
        return "", ""

    lines = normalized.split("\n")
    first_line = lines[0].strip()
    remaining_lines = lines[1:]

    if len(first_line) > SONG_DESCRIPTION_SUMMARY_LENGTH:
        summary = f"{first_line[:SONG_DESCRIPTION_SUMMARY_LENGTH].rstrip()}…"
        rest_parts = [
            first_line[SONG_DESCRIPTION_SUMMARY_LENGTH:].lstrip(),
            *remaining_lines,
        ]
        return summary, "\n".join(rest_parts).strip()

    return first_line, "\n".join(remaining_lines).strip()


def _build_page_summary(value: str | None) -> tuple[str, bool]:
    normalized = _normalize_display_linebreaks(value).strip()
    if not normalized:
        return "", False

    if len(normalized) <= SONG_PAGE_SUMMARY_MAX_LENGTH:
        return normalized, False

    end = SONG_PAGE_SUMMARY_MAX_LENGTH
    while end < len(normalized) and not normalized[end].isspace():
        end += 1

    return normalized[:end].rstrip(), True


def _fetch_official_prefix_choices() -> tuple[dict[str, str], ...]:
    return tuple(
        {
            "id": str(item.prefix_id),
            "prefix": str(item.prefix or ""),
            "comment": str(item.comment or ""),
        }
        for item in VersePrefix.objects.order_by("prefix", "prefix_id")
    )


def _build_song_cards(search_results, user) -> list[dict[str, object]]:
    cards = []
    saved_search_params = None
    if _is_authenticated(user):
        member_id = get_member_id_from_user(user)
        saved_search_params = load_member_song_search(member_id)
    for result in search_results:
        song = result.song
        description_summary, description_rest = _split_description_for_display(
            song.description
        )
        cards.append(
            {
                "song": song,
                "show_double_slide_marker": (
                    song.slide_display_mode != SongSlideDisplayMode.SINGLE
                ),
                "is_favorite": result.is_favorite,
                "is_validated": song.is_validated,
                "validation_label": _validation_label_for_song(song),
                "licensed_label": _("Chant sous licence") if song.licensed else "",
                "description_summary": description_summary,
                "description_rest": description_rest,
                "can_edit": _can_edit_song(user, song),
                "title_complete": build_song_full_title(song),
                "title_complete_with_tags": build_song_full_title_with_tags(song),
                "genres": [
                    {
                        "kind": tag.kind,
                        "id": tag.id,
                        "label": tag.label,
                        "add_url": (
                            build_song_search_reference_add_url(
                                saved_search_params,
                                kind=tag.kind,
                                reference_id=tag.id,
                            )
                            if saved_search_params
                            else None
                        ),
                    }
                    for tag in result.genre_tags
                ],
                "bands": [
                    {
                        "kind": tag.kind,
                        "id": tag.id,
                        "label": tag.label,
                        "add_url": (
                            build_song_search_reference_add_url(
                                saved_search_params,
                                kind=tag.kind,
                                reference_id=tag.id,
                            )
                            if saved_search_params
                            else None
                        ),
                    }
                    for tag in result.band_tags
                ],
                "artists": [
                    {
                        "kind": tag.kind,
                        "id": tag.id,
                        "label": tag.label,
                        "add_url": (
                            build_song_search_reference_add_url(
                                saved_search_params,
                                kind=tag.kind,
                                reference_id=tag.id,
                            )
                            if saved_search_params
                            else None
                        ),
                    }
                    for tag in result.artist_tags
                ],
                "display_url": result.display_url,
                "modify_url": reverse("modify_song", args=[song.song_id]),
                "print_single_url": result.print_single_url,
                "print_full_url": result.print_full_url,
                "print_single_plain_url": result.print_single_plain_url,
                "print_full_plain_url": result.print_full_plain_url,
            }
        )
    return cards


def _empty_reference_options() -> SongReferenceOptions:
    return SongReferenceOptions(genres=(), bands=(), artists=())


def _fetch_genre_labels(ids: set[int]) -> dict[int, tuple[str, str]]:
    if not ids:
        return {}
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT genre_id, "group", "name"
            FROM "common"."genres"
            WHERE genre_id = ANY(%s)
            ORDER BY "group", "name"
            """,
            [list(ids)],
        )
        return {row[0]: (row[1] or "#", row[2]) for row in cursor.fetchall()}


def _fetch_name_labels(table: str, id_column: str, ids: set[int]) -> dict[int, str]:
    if not ids:
        return {}
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT {id_column}, "name"
            FROM "common"."{table}"
            WHERE {id_column} = ANY(%s)
            ORDER BY "name"
            """,
            [list(ids)],
        )
        return {row[0]: row[1] for row in cursor.fetchall()}


def _get_song_metadata_labels(
    song: Song,
    *,
    search_params: SongSearchParams | None = None,
) -> tuple[
    tuple[dict[str, object], ...],
    tuple[dict[str, object], ...],
    tuple[tuple[str, tuple[dict[str, object], ...]], ...],
]:
    genre_ids = tuple(
        SongGenre.objects.filter(song_id=song.song_id).values_list(
            "genre_id", flat=True
        )
    )
    band_ids = tuple(
        SongBand.objects.filter(song_id=song.song_id).values_list("band_id", flat=True)
    )
    artist_ids = tuple(
        SongArtist.objects.filter(song_id=song.song_id).values_list(
            "artist_id", flat=True
        )
    )

    genre_labels = _fetch_genre_labels(set(genre_ids))
    band_labels = _fetch_name_labels("bands", "band_id", set(band_ids))
    artist_labels = _fetch_name_labels("artists", "artist_id", set(artist_ids))

    grouped_genres: dict[str, list[str]] = {}
    grouped_genre_ids: dict[str, list[int]] = {}
    for genre_id, label_data in genre_labels.items():
        group_name, genre_name = label_data
        normalized_group_name = normalize_genre_group_display_name(group_name)
        grouped_genres.setdefault(normalized_group_name, []).append(genre_name)
        grouped_genre_ids.setdefault(normalized_group_name, []).append(genre_id)

    return (
        tuple(
            {
                "kind": "band",
                "id": item,
                "label": with_band_emoji(label),
                "add_url": (
                    build_song_search_reference_add_url(
                        search_params,
                        kind="band",
                        reference_id=item,
                    )
                    if search_params
                    else None
                ),
            }
            for item in band_ids
            for label in [band_labels.get(item)]
            if label
        ),
        tuple(
            {
                "kind": "artist",
                "id": item,
                "label": with_artist_emoji(label),
                "add_url": (
                    build_song_search_reference_add_url(
                        search_params,
                        kind="artist",
                        reference_id=item,
                    )
                    if search_params
                    else None
                ),
            }
            for item in artist_ids
            for label in [artist_labels.get(item)]
            if label
        ),
        tuple(
            (
                group_name,
                tuple(
                    {
                        "kind": "genre",
                        "id": genre_id,
                        "label": with_music_emoji(name),
                        "add_url": (
                            build_song_search_reference_add_url(
                                search_params,
                                kind="genre",
                                reference_id=genre_id,
                            )
                            if search_params
                            else None
                        ),
                    }
                    for genre_id, name in zip(
                        grouped_genre_ids[group_name],
                        names,
                        strict=False,
                    )
                ),
            )
            for group_name, names in grouped_genres.items()
        ),
    )


def _get_song_validation_label(song: Song) -> str:
    if song.status == SongStatus.VALIDATED:
        return _("Chant validé")
    if song.status == SongStatus.VALIDATED_WITH_CONCERN:
        return _("Chant validé avec des messages")
    return _("Chant non validé")


def _has_active_chorus_block(blocks: list[ParsedSongBlock]) -> bool:
    return any(block.chorus and not block.delete for block in blocks)


def _normalize_song_slide_display_mode(
    raw_value: str | SongSlideDisplayMode | None,
    *,
    has_chorus: bool,
) -> SongSlideDisplayMode:
    try:
        mode = SongSlideDisplayMode(str(raw_value or SongSlideDisplayMode.SINGLE))
    except ValueError:
        mode = SongSlideDisplayMode.SINGLE

    if mode == SongSlideDisplayMode.SINGLE:
        return mode

    if has_chorus:
        if mode == SongSlideDisplayMode.VERSES_BY_PAIRS:
            return SongSlideDisplayMode.CHORUS_THEN_PARALLEL
        return mode

    if mode in {
        SongSlideDisplayMode.CHORUS_THEN_PARALLEL,
        SongSlideDisplayMode.CHORUS_ALWAYS_PARALLEL,
    }:
        return SongSlideDisplayMode.VERSES_BY_PAIRS

    return mode


def _build_song_slide_display_mode_options(
    *,
    has_chorus: bool,
) -> tuple[dict[str, str], ...]:
    options = [
        {
            "value": SongSlideDisplayMode.SINGLE,
            "label": _("Simple"),
        }
    ]
    if has_chorus:
        options.extend(
            [
                {
                    "value": SongSlideDisplayMode.CHORUS_THEN_PARALLEL,
                    "label": _("Refrain seul puis refrain + couplet"),
                },
                {
                    "value": SongSlideDisplayMode.CHORUS_ALWAYS_PARALLEL,
                    "label": _("Refrain et couplet toujours en parallèle"),
                },
            ]
        )
    else:
        options.append(
            {
                "value": SongSlideDisplayMode.VERSES_BY_PAIRS,
                "label": _("Couplets deux par deux"),
            }
        )
    return tuple(options)


def _recalculate_song_status_from_messages(song: Song) -> None:
    if song.status == SongStatus.NOT_VALIDATED:
        next_status = SongStatus.NOT_VALIDATED
    elif SongMessage.objects.filter(
        song_id=song.song_id,
        is_read=False,
    ).exists():
        next_status = SongStatus.VALIDATED_WITH_CONCERN
    else:
        next_status = SongStatus.VALIDATED

    if song.status != next_status:
        song.status = next_status
        song.save(update_fields=["status"])


def _resolve_song_status_from_form(
    song: Song,
    user,
    *,
    validated_checked: bool,
) -> tuple[int, bool, str | None]:
    if not _is_moderator(user):
        return song.status, False, None

    if validated_checked:
        if song.status == SongStatus.NOT_VALIDATED:
            return SongStatus.VALIDATED, True, None
        return song.status, True, None

    if song.status == SongStatus.VALIDATED:
        return SongStatus.NOT_VALIDATED, False, None

    if song.status == SongStatus.VALIDATED_WITH_CONCERN:
        return (
            SongStatus.VALIDATED_WITH_CONCERN,
            False,
            _(
                "La devalidation directe depuis status=2 est ignoree. Le chant doit d'abord revenir explicitement a status=1."
            ),
        )

    return SongStatus.NOT_VALIDATED, False, None


def _get_song_messages_queryset(
    song: Song,
    *,
    unread_only: bool = False,
    unread_first: bool = False,
):
    if song.status == SongStatus.NOT_VALIDATED:
        return SongMessage.objects.none()

    if unread_only:
        return song.messages.filter(is_read=False).order_by("-date", "-message_id")

    ordering = ["-date", "-message_id"]
    if unread_first:
        ordering = ["is_read", *ordering]
    queryset = song.messages.all().order_by(*ordering)
    return queryset


def _song_has_messages(song: Song) -> bool:
    return song.status != SongStatus.NOT_VALIDATED and song.messages.exists()


def _song_has_unread_messages(song: Song) -> bool:
    return (
        song.status != SongStatus.NOT_VALIDATED
        and song.messages.filter(is_read=False).exists()
    )


def _format_song_message_date(message_date) -> str:
    return timezone.localtime(message_date).strftime("%d/%m/%Y %H:%M")


def _build_song_message_toggle_anchor(message_id: int, *, is_read: bool) -> str:
    return f"#song-message-toggle-{message_id}-{1 if is_read else 0}"


def _build_song_messages_popup_markdown(
    song: Song,
    *,
    unread_only: bool,
    include_actions: bool,
) -> str:
    entries: list[str] = []
    inserted_read_separator = False
    for item in _get_song_messages_queryset(
        song,
        unread_only=unread_only,
        unread_first=include_actions and not unread_only,
    ):
        if (
            include_actions
            and not unread_only
            and item.is_read
            and not inserted_read_separator
        ):
            if entries:
                entries.append("---")
            inserted_read_separator = True
        message_text = str(item.message or "").strip()
        if item.is_read:
            message_body = message_text
        else:
            message_body = f"**{message_text}**"

        lines = [
            f"### {_format_song_message_date(item.date)}",
            message_body,
        ]
        if include_actions:
            if item.is_read:
                action_label = _("Marquer non lu")
                action_target = _build_song_message_toggle_anchor(
                    item.message_id,
                    is_read=False,
                )
            else:
                action_label = _("Marquer lu")
                action_target = _build_song_message_toggle_anchor(
                    item.message_id,
                    is_read=True,
                )
            lines.append(f"[{action_label}]({action_target})")
        entries.append("\n\n".join(lines))
    return "\n\n".join(entries)


def _build_block_display_label(
    block: ParsedSongBlock, settings: SongRenderSettings
) -> str:
    if block.chorus:
        return settings.chorus_prefix
    if block.chorus_like:
        return str(block.prefix or "").strip()
    if block.not_c_num:
        return ""
    return settings.verse_label(block.display_num)


def _build_block_display_text(block: ParsedSongBlock) -> str:
    return _normalize_display_linebreaks(block.text).strip()


def _build_block_drag_label(
    block: ParsedSongBlock, settings: SongRenderSettings
) -> str:
    prefix = str(block.prefix or "").strip()
    if prefix:
        return prefix
    if block.chorus:
        return settings.chorus_prefix
    if block.chorus_like or block.not_c_num:
        return ""
    return settings.verse_label(block.display_num)


def _build_block_drag_text(block: ParsedSongBlock) -> str:
    normalized = _build_block_display_text(block)
    if not normalized:
        return _("Bloc vide")

    for line in normalized.split("\n"):
        excerpt = line.strip()
        if excerpt:
            return excerpt
    return _("Bloc vide")


def _as_template_block(
    block: ParsedSongBlock,
    settings: SongRenderSettings,
    verse_max_lines: int,
    verse_max_characters_for_line: int,
) -> dict[str, object]:
    lines = _build_block_display_text(block).split("\n") if block.text else []
    max_line_length = max((len(line) for line in lines), default=0)
    return {
        "row_key": block.row_key,
        "id": block.block_id or "",
        "position": block.num or block.position,
        "type": block.block_type,
        "text": block.text,
        "prefix": block.prefix,
        "followed": block.followed,
        "not_c_num": block.not_c_num,
        "delete": block.delete,
        "display_label": _build_block_display_label(block, settings),
        "display_text": _build_block_display_text(block),
        "drag_label": _build_block_drag_label(block, settings),
        "drag_text": _build_block_drag_text(block),
        "line_count": len(lines),
        "max_line_length": max_line_length,
        "has_too_many_lines": len(lines) > verse_max_lines
        if verse_max_lines > 0
        else False,
        "has_line_too_long": max_line_length > verse_max_characters_for_line
        if verse_max_characters_for_line > 0
        else False,
    }


def _build_modify_song_context(
    request: HttpRequest,
    selected_group,
    song: Song,
    parsed_blocks: list[ParsedSongBlock] | None = None,
) -> dict[str, object]:
    render_settings = SongRenderSettings.from_language(
        getattr(request, "LANGUAGE_CODE", None)
    )
    site_params = get_site_params_for_language(getattr(request, "LANGUAGE_CODE", None))
    verse_max_lines = (
        site_params.verse_max_lines if site_params else DEFAULT_VERSE_MAX_LINES
    )
    verse_max_characters_for_line = (
        site_params.verse_max_characters_for_a_line
        if site_params
        else DEFAULT_VERSE_MAX_CHARS
    )

    blocks = _recalculate_song_blocks(parsed_blocks or _build_blocks_from_song(song))
    has_chorus = _has_active_chorus_block(blocks)
    normalized_slide_display_mode = _normalize_song_slide_display_mode(
        song.slide_display_mode,
        has_chorus=has_chorus,
    )
    song.slide_display_mode = normalized_slide_display_mode
    bands, artists, genre_groups = _get_song_metadata_labels(song)
    page_summary_text, page_summary_truncated = _build_page_summary(song.description)
    member_id = get_member_id_from_user(request.user)
    official_prefixes = _fetch_official_prefix_choices()

    return {
        "selected_group": selected_group,
        "song": song,
        "show_double_slide_marker": (
            song.slide_display_mode != SongSlideDisplayMode.SINGLE
        ),
        "chorus_prefix": render_settings.chorus_prefix,
        "title_complete_with_tags": build_song_full_title_with_tags(song),
        "description_display": _normalize_display_linebreaks(song.description).strip(),
        "page_summary_text": page_summary_text,
        "page_summary_truncated": page_summary_truncated,
        "validation_label": _get_song_validation_label(song),
        "licensed_label": _("Chant sous licence")
        if song.licensed
        else _("Chant hors licence"),
        "links": _prepare_song_links(song.links.all().order_by("link")),
        "bands": bands,
        "artists": artists,
        "genre_groups": genre_groups,
        "is_favorite": _is_song_favorite(song.song_id, member_id),
        "can_edit": _can_edit_song(request.user, song),
        "can_devalidate": _can_devalidate_song(request.user, song),
        "can_moderate_song": _is_moderator(request.user),
        "can_manage_prefix_catalog": _is_moderator(request.user),
        "modify_prefixes_url": reverse("modify_prefixes"),
        "official_prefixes": official_prefixes,
        "show_all_messages_link": bool(
            _is_moderator(request.user) and _song_has_messages(song)
        ),
        "all_messages_popup_markdown": _build_song_messages_popup_markdown(
            song,
            unread_only=False,
            include_actions=True,
        ),
        "display_url": reverse("song", args=[song.song_id]),
        "popup_single_plain_url": f"{reverse('song_text', args=[song.song_id, TEXT_MODE_SINGLE_CHORUS])}?format=plain&layout=popup-copy",
        "popup_full_plain_url": f"{reverse('song_text', args=[song.song_id, TEXT_MODE_FULL_CHORUS])}?format=plain&layout=popup-copy",
        "slide_display_mode_options": _build_song_slide_display_mode_options(
            has_chorus=has_chorus
        ),
        "slide_display_mode_value": normalized_slide_display_mode,
        "verse_max_lines": verse_max_lines,
        "verse_max_characters_for_line": verse_max_characters_for_line,
        "song_blocks": [
            _as_template_block(
                block,
                settings=render_settings,
                verse_max_lines=verse_max_lines,
                verse_max_characters_for_line=verse_max_characters_for_line,
            )
            for block in blocks
            if not block.delete
        ],
    }


def _update_song_from_form(
    song: Song, request: HttpRequest, *, action: str = ""
) -> None:
    song.title = _normalize_inline_text(request.POST.get("title"))
    song.subtitle = _normalize_inline_text(request.POST.get("subtitle"))
    song.description = _normalize_multiline_text(request.POST.get("description"))
    validated_checked = action == "validate_song" or _is_truthy(
        request.POST.get("status_validated")
    )

    parsed_blocks = _parse_song_blocks(request.POST)
    active_blocks = _recalculate_song_blocks(
        [block for block in parsed_blocks if not block.delete]
    )
    song.slide_display_mode = _normalize_song_slide_display_mode(
        request.POST.get("slide_display_mode"),
        has_chorus=_has_active_chorus_block(active_blocks),
    )
    existing_by_id = {verse.verse_id: verse for verse in song.verses.all()}
    song_update_fields = ["title", "subtitle", "description", "slide_display_mode"]
    licensed = "0" if action == "remove_song_license" else request.POST.get("licensed")
    if _is_moderator(request.user) and licensed in {"0", "1"}:
        song.licensed = licensed == "1"
        song_update_fields.append("licensed")
    next_status, should_recalculate_status, status_message = (
        _resolve_song_status_from_form(
            song,
            request.user,
            validated_checked=validated_checked,
        )
    )
    if song.status != next_status:
        song.status = next_status
        song_update_fields.append("status")

    with transaction.atomic():
        song.save(update_fields=song_update_fields)
        for block in active_blocks:
            verse = existing_by_id.pop(block.block_id, None) if block.block_id else None
            if verse is None:
                verse = Verse(song=song)
            verse.num = block.num
            verse.num_verse = block.display_num
            verse.chorus = block.chorus
            verse.chorus_like = block.chorus_like
            verse.followed = block.followed
            verse.notcontinuenumbering = block.not_c_num
            verse.text = block.text
            verse.prefix = block.prefix or None
            verse.save()

        if existing_by_id:
            Verse.objects.filter(verse_id__in=tuple(existing_by_id.keys())).delete()

        if should_recalculate_status:
            _recalculate_song_status_from_messages(song)

    if status_message:
        messages.info(request, status_message)


@transaction.atomic
def _duplicate_song(source: Song, count: int) -> None:
    relations = (
        (
            Verse,
            list(
                source.verses.values(
                    "num",
                    "num_verse",
                    "chorus",
                    "chorus_like",
                    "followed",
                    "notcontinuenumbering",
                    "text",
                    "prefix",
                )
            ),
        ),
        (SongLink, list(source.links.values("link", "type"))),
        (SongGenre, list(source.genre_relations.values("genre_id"))),
        (SongArtist, list(source.artist_relations.values("artist_id"))),
        (SongBand, list(source.band_relations.values("band_id"))),
    )
    fields = {
        "description": source.description,
        "licensed": source.licensed,
        "slide_display_mode": source.slide_display_mode,
        "status": SongStatus.NOT_VALIDATED,
    }
    max_length = Song._meta.get_field("title").max_length
    copy_number = 0
    for _copy in range(count):
        created = False
        while not created:
            copy_number += 1
            suffix = f" - COPIE {copy_number}"
            title = source.title[: max_length - len(suffix)].rstrip() + suffix
            # The unique constraint also protects against concurrent requests.
            copy, created = Song.objects.get_or_create(
                title=title, subtitle=source.subtitle, defaults=fields
            )
        for model, rows in relations:
            model.objects.bulk_create([model(song=copy, **row) for row in rows])


def _handle_song_duplication(request: HttpRequest) -> HttpResponse:
    if not _is_authenticated(request.user):
        raise Http404
    source_id = request.POST.get("song_id", "")
    if not re.fullmatch(r"[0-9]{1,10}", source_id):
        raise Http404
    source = get_object_or_404(Song, pk=int(source_id))
    if not _can_read_song(request.user, source):
        raise Http404

    return_url = reverse("songs")
    if request.GET:
        return_url += f"?{request.GET.urlencode()}"
    count = request.POST.get("copy_count")
    if count not in {str(number) for number in range(1, MAX_SONG_COPIES + 1)}:
        messages.error(request, _("Choisissez un nombre de copies entre 1 et 10."))
        return redirect(return_url)

    count = int(count)
    try:
        _duplicate_song(source, count)
    except DatabaseError:
        logging.getLogger(__name__).exception("Failed to duplicate song %s", source.pk)
        messages.error(request, _("Impossible de dupliquer le chant pour le moment."))
    else:
        messages.success(
            request,
            ngettext(
                "%(count)d copie du chant a été créée.",
                "%(count)d copies du chant ont été créées.",
                count,
            )
            % {"count": count},
        )
    return redirect(return_url)


def _handle_song_post(request: HttpRequest, redirect_url: str) -> HttpResponse:
    action = request.POST.get("action")
    if action == "create_song":
        if not _is_authenticated(request.user):
            raise Http404
        title = _normalize_inline_text(request.POST.get("title"))
        subtitle = _normalize_inline_text(request.POST.get("subtitle"))
        if not title:
            messages.error(request, _("Le titre est obligatoire."))
            return redirect(redirect_url)
        existing_song = (
            Song.objects.filter(title=title, subtitle=subtitle).only("song_id").first()
        )
        if existing_song:
            return redirect("modify_song", song_id=existing_song.song_id)
        try:
            created_song = Song.objects.create(
                title=title,
                subtitle=subtitle,
                description="",
                status=SongStatus.NOT_VALIDATED,
                licensed=False,
            )
        except IntegrityError:
            # Protect against race condition with another create request.
            existing_song = (
                Song.objects.filter(title=title, subtitle=subtitle)
                .only("song_id")
                .first()
            )
            if existing_song:
                return redirect("modify_song", song_id=existing_song.song_id)
            messages.error(request, _("Impossible de créer le chant pour le moment."))
            return redirect(redirect_url)
        return redirect("modify_song", song_id=created_song.song_id)

    song = get_object_or_404(Song, song_id=request.POST.get("song_id"))
    if action == "delete_song":
        if not _can_edit_song(request.user, song):
            raise Http404
        song.delete()
        return redirect(redirect_url)
    raise Http404


def songs(request: HttpRequest) -> HttpResponse:
    selected_group, _selected_via_secret = get_selected_group_state(request)
    member_id = get_member_id_from_user(request.user)
    site_params = get_site_params_for_language(getattr(request, "LANGUAGE_CODE", None))
    verse_max_lines = (
        site_params.verse_max_lines if site_params else DEFAULT_VERSE_MAX_LINES
    )
    verse_max_characters_for_line = (
        site_params.verse_max_characters_for_a_line
        if site_params
        else DEFAULT_VERSE_MAX_CHARS
    )

    if request.method == "POST":
        if request.POST.get("action") == "duplicate_song":
            return _handle_song_duplication(request)
        return _handle_song_post(request, "songs")

    favorites_quick = bool(member_id and _is_truthy(request.GET.get("favorites_quick")))
    moderation_search_results = search_songs_to_moderate(request.user, member_id)
    moderation_quick = bool(
        _is_moderator(request.user)
        and member_id
        and _is_truthy(request.GET.get("moderation_quick"))
    )
    non_validated_search_params = SongSearchParams(validation="non_validated_only")
    non_validated_search_results = search_songs(
        non_validated_search_params,
        request.user,
        member_id,
        verse_max_lines=verse_max_lines,
        verse_max_characters_for_line=verse_max_characters_for_line,
    )
    non_validated_quick = bool(
        _is_moderator(request.user)
        and member_id
        and _is_truthy(request.GET.get("non_validated_quick"))
    )
    rule_violations_quick = bool(
        _is_moderator(request.user)
        and member_id
        and _is_truthy(request.GET.get("rule_violations_only"))
    )
    if moderation_quick:
        applied_search_params = SongSearchParams.empty()
        display_search_params = load_member_song_search(member_id)
        search_results = moderation_search_results
    elif non_validated_quick:
        applied_search_params = non_validated_search_params
        display_search_params = load_member_song_search(member_id)
        search_results = non_validated_search_results
    elif rule_violations_quick:
        display_search_params = load_member_song_search(member_id)
        applied_search_params = replace(
            display_search_params,
            rule_violations_only=True,
        )
        search_results = search_songs(
            applied_search_params,
            request.user,
            member_id,
            verse_max_lines=verse_max_lines,
            verse_max_characters_for_line=verse_max_characters_for_line,
        )
    elif favorites_quick:
        # Temporary view: ignore and do not overwrite the persisted member search.
        applied_search_params = SongSearchParams(favorites_only=True)
        display_search_params = load_member_song_search(member_id)
        search_results = search_songs(
            applied_search_params,
            request.user,
            member_id,
            verse_max_lines=verse_max_lines,
            verse_max_characters_for_line=verse_max_characters_for_line,
        )
    else:
        applied_search_params = get_active_song_search(request, member_id)
        display_search_params = applied_search_params
        search_results = search_songs(
            applied_search_params,
            request.user,
            member_id,
            verse_max_lines=verse_max_lines,
            verse_max_characters_for_line=verse_max_characters_for_line,
        )
    song_cards = _build_song_cards(search_results.results, request.user)
    active_search_tags = (
        build_active_song_search_reference_tags(display_search_params)
        if member_id
        else ()
    )
    reference_options = (
        get_reference_options()
        if _is_authenticated(request.user)
        else _empty_reference_options()
    )

    return render(
        request,
        "song/songs.html",
        {
            **seo_context(
                title=_("Catalogue de chants | Lyrics Slide Show"),
                description=SONGS_DESCRIPTION,
                canonical=canonical_reverse("songs"),
                index=False,
            ),
            "selected_group": selected_group,
            "search_params": display_search_params,
            "reference_options": reference_options,
            "song_cards": song_cards,
            "active_search_tags": active_search_tags,
            "displayed_count": search_results.displayed_count,
            "search_count": search_results.search_count,
            "catalog_count": search_results.catalog_count,
            "can_use_favorites": bool(member_id),
            "can_use_advanced_search": _is_authenticated(request.user),
            "can_use_rule_violations_quick": _is_moderator(request.user),
            "can_create_song": _is_authenticated(request.user),
            "max_song_copies": MAX_SONG_COPIES,
            "can_use_moderation_quick": bool(
                _is_moderator(request.user) and moderation_search_results.results
            ),
            "can_use_non_validated_quick": bool(
                _is_moderator(request.user) and non_validated_search_results.results
            ),
            "song_identity_pairs": list(Song.objects.values_list("title", "subtitle"))
            if _is_authenticated(request.user)
            else [],
            "favorites_toggle_query": "favorites_quick=1",
            "favorites_quick_active": favorites_quick,
            "moderation_toggle_query": "moderation_quick=1",
            "moderation_quick_active": moderation_quick,
            "non_validated_toggle_query": "non_validated_quick=1",
            "non_validated_quick_active": non_validated_quick,
            "rule_violations_toggle_query": "rule_violations_only=1",
            "rule_violations_quick_active": rule_violations_quick,
            "song_search_count_help": _(
                "Nombre de chants retournés par la recherche sauvegardée"
            ),
            "song_catalog_count_help": _("Nombre total de chants en base de données"),
        },
    )


def song_catalogue(request: HttpRequest) -> HttpResponse:
    selected_group, _selected_via_secret = get_selected_group_state(request)
    page_param = request.GET.get("page")
    raw_page = str(page_param).strip() if page_param is not None else ""
    if page_param is not None and not raw_page:
        raise Http404
    if raw_page and not raw_page.isdecimal():
        raise Http404

    page_number = int(raw_page) if raw_page else 1
    if page_number < 1:
        raise Http404
    if raw_page and page_number == 1:
        return redirect("song_catalogue", permanent=True)

    paginator = Paginator(
        Song.objects.filter(licensed=False).order_by("title", "subtitle", "song_id"),
        SONG_CATALOGUE_PAGE_SIZE,
    )
    try:
        page_obj = paginator.page(page_number)
    except EmptyPage as exc:
        raise Http404 from exc

    catalogue_items = [
        {
            "song": song,
            "title_complete": build_song_full_title(song),
            "display_url": reverse("song", args=[song.song_id]),
        }
        for song in page_obj.object_list
    ]
    catalogue_url = reverse("song_catalogue")
    canonical = canonical_reverse("song_catalogue")
    if page_number > 1:
        canonical = f"{canonical}?page={page_number}"

    return render(
        request,
        "song/song_catalogue.html",
        {
            **seo_context(
                title=_("Catalogue des chants | Lyrics Slide Show"),
                description=_(
                    "Consultez le catalogue public des paroles de chants disponibles dans Lyrics Slide Show."
                ),
                canonical=canonical,
                index=True,
            ),
            "selected_group": selected_group,
            "catalogue_items": catalogue_items,
            "page_obj": page_obj,
            "paginator": paginator,
            "catalogue_url": catalogue_url,
        },
    )


def modify_genres(request: HttpRequest) -> HttpResponse:
    if not _is_moderator(request.user):
        raise Http404

    selected_group, _selected_via_secret = get_selected_group_state(request)
    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action != "save":
            messages.error(request, _("Action inconnue."))
            return redirect("modify_genres")
        _save_genres(request)
        return redirect("modify_genres")

    return render(
        request,
        "song/modify_genres.html",
        {
            "selected_group": selected_group,
            "item_rows": _fetch_genre_rows(),
        },
    )


def modify_artists(request: HttpRequest) -> HttpResponse:
    if not _is_moderator(request.user):
        raise Http404

    selected_group, _selected_via_secret = get_selected_group_state(request)
    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action != "save":
            messages.error(request, _("Action inconnue."))
            return redirect("modify_artists")
        _save_name_items(
            request,
            page_label=_("Artistes"),
            table_name="artists",
            id_column="artist_id",
            relation_table="s_song_artists",
            relation_id_column="artist_id",
        )
        return redirect("modify_artists")

    return render(
        request,
        "song/modify_artists.html",
        {
            "selected_group": selected_group,
            "item_rows": _fetch_name_item_rows(
                table_name="artists",
                id_column="artist_id",
                relation_table="s_song_artists",
                relation_id_column="artist_id",
            ),
        },
    )


def modify_bands(request: HttpRequest) -> HttpResponse:
    if not _is_moderator(request.user):
        raise Http404

    selected_group, _selected_via_secret = get_selected_group_state(request)
    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action != "save":
            messages.error(request, _("Action inconnue."))
            return redirect("modify_bands")
        _save_name_items(
            request,
            page_label=_("Groupes de musiques"),
            table_name="bands",
            id_column="band_id",
            relation_table="s_song_bands",
            relation_id_column="band_id",
        )
        return redirect("modify_bands")

    return render(
        request,
        "song/modify_bands.html",
        {
            "selected_group": selected_group,
            "item_rows": _fetch_name_item_rows(
                table_name="bands",
                id_column="band_id",
                relation_table="s_song_bands",
                relation_id_column="band_id",
            ),
        },
    )


def modify_prefixes(request: HttpRequest) -> HttpResponse:
    if not _is_moderator(request.user):
        raise Http404

    selected_group, _selected_via_secret = get_selected_group_state(request)
    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action != "save":
            messages.error(request, _("Action inconnue."))
            return redirect("modify_prefixes")
        _save_prefixes(request)
        return redirect("modify_prefixes")

    return render(
        request,
        "song/modify_prefixes.html",
        {
            "selected_group": selected_group,
            "item_rows": _fetch_prefix_rows(),
        },
    )


def _fetch_genre_rows() -> list[dict[str, object]]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT g.genre_id, g."group", g."name", COUNT(sg.song_id) AS usage_count
            FROM "common"."genres" g
            LEFT JOIN "lss"."s_song_genres" sg ON sg.genre_id = g.genre_id
            GROUP BY g.genre_id, g."group", g."name"
            ORDER BY g."group", g."name", g.genre_id
            """
        )
        rows = cursor.fetchall()

    return [
        {
            "genre_id": int(row[0]),
            "group": str(row[1] or ""),
            "name": str(row[2] or ""),
            "usage_count": int(row[3] or 0),
            "is_used": int(row[3] or 0) > 0,
        }
        for row in rows
    ]


def _parse_genre_rows(post_data) -> tuple[str, str, dict[int, dict[str, object]]]:
    new_group = str(post_data.get("new_group") or "").strip()
    new_name = str(post_data.get("new_name") or "").strip()
    rows_by_id: dict[int, dict[str, object]] = {}

    for key, value in post_data.items():
        match = GENRE_ROW_FIELD_PATTERN.match(key)
        if not match:
            continue
        genre_id = int(match.group("genre_id"))
        field = match.group("field")
        row = rows_by_id.setdefault(
            genre_id, {"group": "", "name": "", "delete": False}
        )
        if field == "delete":
            row["delete"] = _is_truthy(value)
        else:
            row[field] = str(value or "").strip()

    return new_group, new_name, rows_by_id


def _save_genres(request: HttpRequest) -> None:
    new_group, new_name, parsed_rows = _parse_genre_rows(request.POST)
    success_parts: list[str] = []
    error_parts: list[str] = []

    created_count = 0
    updated_count = 0
    deleted_count = 0

    existing_rows = _fetch_genre_rows()
    existing_by_id = {int(item["genre_id"]): item for item in existing_rows}

    if new_group or new_name:
        if new_group and new_name:
            try:
                with connection.cursor() as cursor:
                    cursor.execute(
                        'INSERT INTO "common"."genres" ("group", "name") VALUES (%s, %s)',
                        [new_group, new_name],
                    )
                created_count += 1
            except IntegrityError:
                error_parts.append(
                    _(
                        "Création impossible pour le nouveau genre (%(group)s / %(name)s)."
                    )
                    % {
                        "group": new_group,
                        "name": new_name,
                    }
                )
        else:
            error_parts.append(
                _("Pour créer un genre, renseignez à la fois le groupe et le nom.")
            )

    for genre_id, values in parsed_rows.items():
        existing = existing_by_id.get(genre_id)
        if not existing:
            continue

        if bool(values.get("delete")):
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute(
                            'DELETE FROM "common"."genres" WHERE genre_id = %s',
                            [genre_id],
                        )
                deleted_count += 1
            except Exception:
                error_parts.append(
                    _("Suppression impossible pour le genre #%(genre_id)s.")
                    % {"genre_id": genre_id}
                )
            continue

        new_group_value = str(values.get("group") or "").strip()
        new_name_value = str(values.get("name") or "").strip()
        if not new_group_value or not new_name_value:
            error_parts.append(
                _(
                    "Mise à jour ignorée pour le genre #%(genre_id)s (groupe et nom obligatoires)."
                )
                % {
                    "genre_id": genre_id,
                }
            )
            continue

        old_group = str(existing.get("group") or "").strip()
        old_name = str(existing.get("name") or "").strip()
        if old_group == new_group_value and old_name == new_name_value:
            continue

        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    'UPDATE "common"."genres" SET "group" = %s, "name" = %s WHERE genre_id = %s',
                    [new_group_value, new_name_value, genre_id],
                )
            updated_count += 1
        except IntegrityError:
            error_parts.append(
                _("Mise à jour impossible pour le genre #%(genre_id)s.")
                % {"genre_id": genre_id}
            )

    if created_count:
        success_parts.append(_("%(count)s création(s)") % {"count": created_count})
    if updated_count:
        success_parts.append(_("%(count)s mise(s) à jour") % {"count": updated_count})
    if deleted_count:
        success_parts.append(_("%(count)s suppression(s)") % {"count": deleted_count})

    if success_parts:
        messages.success(
            request,
            _("Genres enregistrés : %(summary)s.")
            % {"summary": ", ".join(success_parts)},
        )
    if error_parts:
        messages.error(request, " ".join(error_parts))


def _fetch_name_item_rows(
    *,
    table_name: str,
    id_column: str,
    relation_table: str,
    relation_id_column: str,
) -> list[dict[str, object]]:
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT i."{id_column}", i."name", COUNT(r.song_id) AS usage_count
            FROM "common"."{table_name}" i
            LEFT JOIN "lss"."{relation_table}" r ON r."{relation_id_column}" = i."{id_column}"
            GROUP BY i."{id_column}", i."name"
            ORDER BY i."name", i."{id_column}"
            """
        )
        rows = cursor.fetchall()

    return [
        {
            "item_id": int(row[0]),
            "name": str(row[1] or ""),
            "usage_count": int(row[2] or 0),
            "is_used": int(row[2] or 0) > 0,
        }
        for row in rows
    ]


def _fetch_prefix_rows() -> list[dict[str, object]]:
    usage_by_prefix = {
        str(item["prefix"] or ""): int(item["usage_count"] or 0)
        for item in Verse.objects.filter(chorus_like=True)
        .exclude(prefix__isnull=True)
        .exclude(prefix="")
        .values("prefix")
        .annotate(usage_count=Count("verse_id"))
    }
    return [
        {
            "prefix_id": int(item.prefix_id),
            "prefix": str(item.prefix or ""),
            "comment": str(item.comment or ""),
            "usage_count": usage_by_prefix.get(str(item.prefix or ""), 0),
        }
        for item in VersePrefix.objects.order_by("prefix", "prefix_id")
    ]


def _parse_name_rows(post_data) -> tuple[str, dict[int, dict[str, object]]]:
    new_name = str(post_data.get("new_name") or "").strip()
    rows_by_id: dict[int, dict[str, object]] = {}

    for key, value in post_data.items():
        match = NAME_ROW_FIELD_PATTERN.match(key)
        if not match:
            continue
        item_id = int(match.group("item_id"))
        field = match.group("field")
        row = rows_by_id.setdefault(item_id, {"name": "", "delete": False})
        if field == "delete":
            row["delete"] = _is_truthy(value)
        else:
            row[field] = str(value or "").strip()

    return new_name, rows_by_id


def _parse_prefix_rows(post_data) -> tuple[str, str, dict[int, dict[str, object]]]:
    new_prefix = _normalize_inline_text(post_data.get("new_prefix"))
    new_comment = _normalize_inline_text(post_data.get("new_comment"))
    rows_by_id: dict[int, dict[str, object]] = {}

    for key, value in post_data.items():
        match = PREFIX_ROW_FIELD_PATTERN.match(key)
        if not match:
            continue
        prefix_id = int(match.group("prefix_id"))
        field = match.group("field")
        row = rows_by_id.setdefault(
            prefix_id, {"prefix": "", "comment": "", "delete": False}
        )
        if field == "delete":
            row["delete"] = _is_truthy(value)
        else:
            row[field] = _normalize_inline_text(value)

    return new_prefix, new_comment, rows_by_id


def _debug_metadata_event(event: str, *, exc_info=False, **context) -> None:
    if not settings.DEBUG:
        return
    metadata_logger.debug("%s %s", event, context, exc_info=exc_info)


def _common_primary_key_constraint_name(table_name: str) -> str:
    return f"{table_name}_pkey"


def _integrity_error_constraint_name(exc: IntegrityError) -> str:
    cause = getattr(exc, "__cause__", None)
    diag = getattr(cause, "diag", None)
    return str(getattr(diag, "constraint_name", "") or "")


def _is_common_primary_key_integrity_error(
    exc: IntegrityError, *, table_name: str
) -> bool:
    constraint_name = _common_primary_key_constraint_name(table_name)
    if _integrity_error_constraint_name(exc) == constraint_name:
        return True
    return f'unique constraint "{constraint_name}"' in str(exc)


def _sync_common_identity_sequence(*, table_name: str, id_column: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            f'''
            SELECT setval(
                pg_get_serial_sequence(%s, %s),
                COALESCE((SELECT MAX("{id_column}") FROM "common"."{table_name}"), 0) + 1,
                false
            )
            ''',
            [f"common.{table_name}", id_column],
        )


def _insert_common_name_item(*, table_name: str, name: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            f'INSERT INTO "common"."{table_name}" ("name") VALUES (%s)',
            [name],
        )


def _save_name_items(
    request: HttpRequest,
    *,
    page_label,
    table_name: str,
    id_column: str,
    relation_table: str,
    relation_id_column: str,
) -> None:
    new_name, parsed_rows = _parse_name_rows(request.POST)
    success_parts: list[str] = []
    error_parts: list[str] = []

    created_count = 0
    updated_count = 0
    deleted_count = 0

    existing_rows = _fetch_name_item_rows(
        table_name=table_name,
        id_column=id_column,
        relation_table=relation_table,
        relation_id_column=relation_id_column,
    )
    existing_by_id = {int(item["item_id"]): item for item in existing_rows}
    _debug_metadata_event(
        "name_items_save_start",
        table_name=table_name,
        id_column=id_column,
        new_name=new_name,
        parsed_rows=parsed_rows,
        existing_ids=sorted(existing_by_id),
        post_keys=list(request.POST.keys()),
        user=str(
            getattr(request.user, "username", "")
            or getattr(request.user, "email", "")
            or ""
        ),
    )

    if new_name:
        _debug_metadata_event(
            "name_item_create_attempt",
            table_name=table_name,
            name=new_name,
        )
        try:
            _insert_common_name_item(table_name=table_name, name=new_name)
            created_count += 1
            _debug_metadata_event(
                "name_item_create_success",
                table_name=table_name,
                name=new_name,
            )
        except IntegrityError as exc:
            _debug_metadata_event(
                "name_item_create_integrity_error",
                table_name=table_name,
                name=new_name,
                error=repr(exc),
                exc_info=True,
            )
            if _is_common_primary_key_integrity_error(exc, table_name=table_name):
                _debug_metadata_event(
                    "name_item_create_sequence_resync_attempt",
                    table_name=table_name,
                    id_column=id_column,
                    name=new_name,
                )
                try:
                    _sync_common_identity_sequence(
                        table_name=table_name, id_column=id_column
                    )
                    _insert_common_name_item(table_name=table_name, name=new_name)
                    created_count += 1
                    _debug_metadata_event(
                        "name_item_create_retry_success",
                        table_name=table_name,
                        id_column=id_column,
                        name=new_name,
                    )
                except IntegrityError as retry_exc:
                    _debug_metadata_event(
                        "name_item_create_retry_integrity_error",
                        table_name=table_name,
                        id_column=id_column,
                        name=new_name,
                        error=repr(retry_exc),
                        exc_info=True,
                    )
                    error_parts.append(
                        _('Création impossible pour %(item)s "%(name)s".')
                        % {"item": page_label, "name": new_name}
                    )
            else:
                error_parts.append(
                    _('Création impossible pour %(item)s "%(name)s".')
                    % {"item": page_label, "name": new_name}
                )

    for item_id, values in parsed_rows.items():
        existing = existing_by_id.get(item_id)
        if not existing:
            _debug_metadata_event(
                "name_item_missing_existing_row",
                table_name=table_name,
                item_id=item_id,
                values=values,
            )
            continue

        if bool(values.get("delete")):
            _debug_metadata_event(
                "name_item_delete_attempt",
                table_name=table_name,
                item_id=item_id,
                existing_name=str(existing.get("name") or ""),
            )
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute(
                            f'DELETE FROM "common"."{table_name}" WHERE "{id_column}" = %s',
                            [item_id],
                        )
                deleted_count += 1
                _debug_metadata_event(
                    "name_item_delete_success",
                    table_name=table_name,
                    item_id=item_id,
                )
            except Exception as exc:
                _debug_metadata_event(
                    "name_item_delete_error",
                    table_name=table_name,
                    item_id=item_id,
                    error=repr(exc),
                    exc_info=True,
                )
                error_parts.append(
                    _("Suppression impossible pour %(item)s #%(item_id)s.")
                    % {
                        "item": page_label,
                        "item_id": item_id,
                    }
                )
            continue

        new_name_value = str(values.get("name") or "").strip()
        if not new_name_value:
            error_parts.append(
                _("Mise à jour ignorée pour %(item)s #%(item_id)s (nom obligatoire).")
                % {
                    "item": page_label,
                    "item_id": item_id,
                }
            )
            continue

        old_name = str(existing.get("name") or "").strip()
        if old_name == new_name_value:
            _debug_metadata_event(
                "name_item_update_unchanged",
                table_name=table_name,
                item_id=item_id,
                name=new_name_value,
            )
            continue

        _debug_metadata_event(
            "name_item_update_attempt",
            table_name=table_name,
            item_id=item_id,
            old_name=old_name,
            new_name=new_name_value,
        )
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    f'UPDATE "common"."{table_name}" SET "name" = %s WHERE "{id_column}" = %s',
                    [new_name_value, item_id],
                )
            updated_count += 1
            _debug_metadata_event(
                "name_item_update_success",
                table_name=table_name,
                item_id=item_id,
                old_name=old_name,
                new_name=new_name_value,
            )
        except IntegrityError as exc:
            _debug_metadata_event(
                "name_item_update_integrity_error",
                table_name=table_name,
                item_id=item_id,
                old_name=old_name,
                new_name=new_name_value,
                error=repr(exc),
                exc_info=True,
            )
            error_parts.append(
                _("Mise à jour impossible pour %(item)s #%(item_id)s.")
                % {
                    "item": page_label,
                    "item_id": item_id,
                }
            )

    if created_count:
        success_parts.append(_("%(count)s création(s)") % {"count": created_count})
    if updated_count:
        success_parts.append(_("%(count)s mise(s) à jour") % {"count": updated_count})
    if deleted_count:
        success_parts.append(_("%(count)s suppression(s)") % {"count": deleted_count})

    if success_parts:
        messages.success(
            request,
            _("%(item)s enregistrés : %(summary)s.")
            % {
                "item": page_label,
                "summary": ", ".join(success_parts),
            },
        )
    if error_parts:
        messages.error(request, " ".join(error_parts))

    _debug_metadata_event(
        "name_items_save_done",
        table_name=table_name,
        created_count=created_count,
        updated_count=updated_count,
        deleted_count=deleted_count,
        error_parts=[str(item) for item in error_parts],
        success_parts=[str(item) for item in success_parts],
    )


def _save_prefixes(request: HttpRequest) -> None:
    new_prefix, new_comment, parsed_rows = _parse_prefix_rows(request.POST)
    success_parts: list[str] = []
    error_parts: list[str] = []

    created_count = 0
    updated_count = 0
    deleted_count = 0

    existing_rows = _fetch_prefix_rows()
    existing_by_id = {int(item["prefix_id"]): item for item in existing_rows}

    if new_prefix or new_comment:
        if new_prefix:
            try:
                VersePrefix.objects.create(
                    prefix=new_prefix,
                    comment=new_comment or None,
                )
                created_count += 1
            except IntegrityError:
                error_parts.append(
                    _('Création impossible pour le préfixe "%(prefix)s".')
                    % {"prefix": new_prefix}
                )
        else:
            error_parts.append(
                _("Pour créer un préfixe officiel, le préfixe est obligatoire.")
            )

    for prefix_id, values in parsed_rows.items():
        existing = existing_by_id.get(prefix_id)
        if not existing:
            continue

        item = VersePrefix.objects.filter(prefix_id=prefix_id).first()
        if item is None:
            continue

        if bool(values.get("delete")):
            item.delete()
            deleted_count += 1
            continue

        new_prefix_value = _normalize_inline_text(values.get("prefix"))
        new_comment_value = _normalize_inline_text(values.get("comment"))
        if not new_prefix_value:
            error_parts.append(
                _(
                    "Mise à jour ignorée pour le préfixe #%(prefix_id)s (préfixe obligatoire)."
                )
                % {
                    "prefix_id": prefix_id,
                }
            )
            continue

        old_prefix = _normalize_inline_text(existing.get("prefix"))
        old_comment = _normalize_inline_text(existing.get("comment"))
        if old_prefix == new_prefix_value and old_comment == new_comment_value:
            continue

        item.prefix = new_prefix_value
        item.comment = new_comment_value or None
        try:
            item.save(update_fields=["prefix", "comment"])
            updated_count += 1
        except IntegrityError:
            error_parts.append(
                _("Mise à jour impossible pour le préfixe #%(prefix_id)s.")
                % {"prefix_id": prefix_id}
            )

    if created_count:
        success_parts.append(_("%(count)s création(s)") % {"count": created_count})
    if updated_count:
        success_parts.append(_("%(count)s mise(s) à jour") % {"count": updated_count})
    if deleted_count:
        success_parts.append(_("%(count)s suppression(s)") % {"count": deleted_count})

    if success_parts:
        messages.success(
            request,
            _("Préfixes enregistrés : %(summary)s.")
            % {"summary": ", ".join(success_parts)},
        )
    if error_parts:
        messages.error(request, " ".join(error_parts))


def song(request: HttpRequest, song_id: int) -> HttpResponse:
    selected_group, _selected_via_secret = get_selected_group_state(request)
    song_object = get_object_or_404(
        Song.objects.prefetch_related("verses", "messages", "links"),
        song_id=song_id,
    )
    if not _can_read_song(request.user, song_object):
        raise Http404

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "toggle_favorite":
            _toggle_song_favorite(song_object, get_member_id_from_user(request.user))
            return redirect("song", song_id=song_object.song_id)
        if action == "delete_song":
            return _handle_song_post(request, "songs")
        if action == "add_message":
            if not _can_report_message(request.user, song_object):
                raise Http404
            message = (request.POST.get("message") or "").strip()
            if message:
                with transaction.atomic():
                    SongMessage.objects.create(
                        song=song_object,
                        message=message,
                        is_read=False,
                        date=timezone.now(),
                    )
                    _recalculate_song_status_from_messages(song_object)
                return redirect("song", song_id=song_object.song_id)

    description_summary, description_rest = _split_description_for_display(
        song_object.description
    )
    page_summary_text, page_summary_truncated = _build_page_summary(
        song_object.description
    )
    validation_label = _validation_label_for_song(song_object)

    member_id = get_member_id_from_user(request.user)
    is_favorite = _is_song_favorite(song_object.song_id, member_id)
    saved_search_params = load_member_song_search(member_id) if member_id else None
    bands, artists, genre_groups = _get_song_metadata_labels(
        song_object,
        search_params=saved_search_params,
    )
    can_report = _can_report_message(request.user, song_object)
    render_settings = SongRenderSettings.from_language(
        getattr(request, "LANGUAGE_CODE", None)
    )
    text_artifacts = build_song_text_artifacts(song_object, settings=render_settings)
    unread_messages_popup_markdown = _build_song_messages_popup_markdown(
        song_object,
        unread_only=True,
        include_actions=False,
    )

    return render(
        request,
        "song/song.html",
        {
            **(
                seo_context(
                    title=_("Paroles de %(title)s – Lyrics Slide Show")
                    % {"title": text_artifacts.full_title},
                    description=build_song_meta_description(song_object),
                    path=reverse("song", args=[song_object.song_id]),
                    index=True,
                    og_type="article",
                )
                if not song_object.licensed
                else {}
            ),
            "selected_group": selected_group,
            "song": song_object,
            "show_double_slide_marker": (
                song_object.slide_display_mode != SongSlideDisplayMode.SINGLE
            ),
            "description_display": _normalize_display_linebreaks(
                song_object.description
            ).strip(),
            "page_summary_text": page_summary_text,
            "page_summary_truncated": page_summary_truncated,
            "description_summary": description_summary,
            "description_rest": description_rest,
            "validation_label": validation_label,
            "licensed_label": _("Chant sous licence")
            if song_object.licensed
            else _("Chant hors licence"),
            "is_favorite": is_favorite,
            "can_edit": _can_edit_song(request.user, song_object),
            "can_report_message": can_report,
            "message_error": request.method == "POST"
            and request.POST.get("action") == "add_message"
            and not bool((request.POST.get("message") or "").strip()),
            "show_unread_messages_link": bool(
                member_id and unread_messages_popup_markdown
            ),
            "unread_messages_popup_markdown": unread_messages_popup_markdown,
            "links": _prepare_song_links(song_object.links.all().order_by("link")),
            "bands": bands,
            "artists": artists,
            "genre_groups": genre_groups,
            "title_complete": text_artifacts.full_title,
            "title_complete_with_tags": text_artifacts.full_title_with_tags,
            "text_short_html": text_artifacts.short_text_html,
            "text_long_html": text_artifacts.short_text_html,
            "display_url": reverse("song", args=[song_object.song_id]),
            "print_single_url": reverse(
                "song_text", args=[song_object.song_id, TEXT_MODE_SINGLE_CHORUS]
            ),
            "print_full_url": reverse(
                "song_text", args=[song_object.song_id, TEXT_MODE_FULL_CHORUS]
            ),
            "print_single_plain_url": f"{reverse('song_text', args=[song_object.song_id, TEXT_MODE_SINGLE_CHORUS])}?format=plain",
            "print_full_plain_url": f"{reverse('song_text', args=[song_object.song_id, TEXT_MODE_FULL_CHORUS])}?format=plain",
            "popup_single_plain_url": f"{reverse('song_text', args=[song_object.song_id, TEXT_MODE_SINGLE_CHORUS])}?format=plain&layout=popup-copy",
            "popup_full_plain_url": f"{reverse('song_text', args=[song_object.song_id, TEXT_MODE_FULL_CHORUS])}?format=plain&layout=popup-copy",
        },
    )


def modify_song(request: HttpRequest, song_id: int) -> HttpResponse:
    selected_group, _selected_via_secret = get_selected_group_state(request)
    song_object = get_object_or_404(
        Song.objects.prefetch_related("verses", "links"), song_id=song_id
    )
    if not _is_authenticated(request.user):
        raise Http404

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action == "toggle_favorite":
            _toggle_song_favorite(song_object, get_member_id_from_user(request.user))
            return redirect("modify_song", song_id=song_object.song_id)
        if action == "devalidate_song":
            if not (_is_moderator(request.user) and song_object.is_validated):
                raise Http404
            original_status = song_object.status
            if song_object.status == SongStatus.VALIDATED_WITH_CONCERN:
                _recalculate_song_status_from_messages(song_object)
            if _can_devalidate_song(request.user, song_object):
                if original_status == SongStatus.VALIDATED_WITH_CONCERN:
                    messages.info(
                        request,
                        _(
                            "Le chant doit d'abord repasser explicitement par l'état validé avant d'être dévalidé."
                        ),
                    )
                    return redirect("modify_song", song_id=song_object.song_id)
                song_object.status = SongStatus.NOT_VALIDATED
                song_object.save(update_fields=["status"])
                return redirect("modify_song", song_id=song_object.song_id)
            messages.info(
                request,
                _(
                    "Impossible de dévalider ce chant tant qu'il reste des demandes de modification non lues."
                ),
            )
            return redirect("modify_song", song_id=song_object.song_id)

        if action in {"validate_song", "remove_song_license"}:
            if not _is_moderator(request.user):
                raise Http404
            with transaction.atomic():
                locked_song = get_object_or_404(
                    Song.objects.select_for_update(), pk=song_object.pk
                )
                if (
                    action == "validate_song"
                    and locked_song.status != SongStatus.NOT_VALIDATED
                ):
                    raise Http404
                if action == "remove_song_license" and not locked_song.licensed:
                    raise Http404
                _update_song_from_form(locked_song, request, action=action)
            return redirect("modify_song", song_id=song_object.song_id)

        if not _can_edit_song(request.user, song_object):
            raise Http404
        _update_song_from_form(song_object, request)
        submit_intent = (request.POST.get("submit_intent") or "save").strip()
        next_url = (request.POST.get("next_url") or "").strip()
        if submit_intent == "save_and_exit":
            if next_url and url_has_allowed_host_and_scheme(
                next_url,
                allowed_hosts={request.get_host()},
                require_https=request.is_secure(),
            ):
                return redirect(next_url)
            return redirect("song", song_id=song_object.song_id)
        return redirect("modify_song", song_id=song_object.song_id)

    return render(
        request,
        "song/modify_song.html",
        _build_modify_song_context(request, selected_group, song_object),
    )


def update_song_message_read_state(
    request: HttpRequest,
    message_id: int,
) -> HttpResponse:
    if request.method != "POST" or not _is_moderator(request.user):
        raise Http404

    message = get_object_or_404(
        SongMessage.objects.select_related("song"), message_id=message_id
    )
    is_read = _is_truthy(request.POST.get("is_read"))

    with transaction.atomic():
        if message.is_read != is_read:
            message.is_read = is_read
            message.save(update_fields=["is_read"])
        _recalculate_song_status_from_messages(message.song)

    return HttpResponse(status=204)


def song_metadata(request: HttpRequest, song_id: int) -> HttpResponse:
    selected_group, _selected_via_secret = get_selected_group_state(request)
    song_object = get_object_or_404(
        Song.objects.prefetch_related("links"), song_id=song_id
    )
    if not _can_read_song(request.user, song_object):
        raise Http404

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action == "toggle_favorite":
            _toggle_song_favorite(song_object, get_member_id_from_user(request.user))
            return redirect("song_metadata", song_id=song_object.song_id)
        if action == "delete_song":
            return _handle_song_post(request, "songs")
        if not _can_edit_song(request.user, song_object):
            raise Http404
        _update_song_metadata_from_form(song_object, request)
        return redirect("song_metadata", song_id=song_object.song_id)

    metadata_links = _prepare_song_links(song_object.links.all().order_by("link"))
    link_type_options = _get_song_link_type_options()
    bands, artists, genre_groups = _get_song_metadata_labels(song_object)
    reference_options = get_reference_options()
    selected_genre_ids = set(
        SongGenre.objects.filter(song_id=song_object.song_id).values_list(
            "genre_id", flat=True
        )
    )
    selected_band_ids = set(
        SongBand.objects.filter(song_id=song_object.song_id).values_list(
            "band_id", flat=True
        )
    )
    selected_artist_ids = set(
        SongArtist.objects.filter(song_id=song_object.song_id).values_list(
            "artist_id", flat=True
        )
    )

    def split_reference_options(
        options, selected_ids: set[int]
    ) -> tuple[tuple[dict[str, object], ...], tuple[dict[str, object], ...]]:
        selected_items: list[dict[str, object]] = []
        available_items: list[dict[str, object]] = []
        for item in options:
            payload = {
                "id": item.id,
                "label": item.label,
            }
            if item.id in selected_ids:
                selected_items.append(payload)
            else:
                available_items.append(payload)
        return (tuple(selected_items), tuple(available_items))

    genres_selected, genres_available = split_reference_options(
        reference_options.genres, selected_genre_ids
    )
    bands_selected, bands_available = split_reference_options(
        reference_options.bands, selected_band_ids
    )
    artists_selected, artists_available = split_reference_options(
        reference_options.artists, selected_artist_ids
    )
    page_summary_text, page_summary_truncated = _build_page_summary(
        song_object.description
    )

    return render(
        request,
        "song/metadata.html",
        {
            "selected_group": selected_group,
            "song": song_object,
            "page_summary_text": page_summary_text,
            "page_summary_truncated": page_summary_truncated,
            "description_display": _normalize_display_linebreaks(
                song_object.description
            ).strip(),
            "show_double_slide_marker": (
                song_object.slide_display_mode != SongSlideDisplayMode.SINGLE
            ),
            "title_complete_with_tags": build_song_full_title_with_tags(song_object),
            "metadata_links": metadata_links,
            "link_type_options": link_type_options,
            "new_link_default_type": SongLinkType.SCORE,
            "genre_groups": genre_groups,
            "artists": artists,
            "bands": bands,
            "metadata_genres_selected": genres_selected,
            "metadata_genres_available": genres_available,
            "metadata_bands_selected": bands_selected,
            "metadata_bands_available": bands_available,
            "metadata_artists_selected": artists_selected,
            "metadata_artists_available": artists_available,
            "is_favorite": _is_song_favorite(
                song_object.song_id, get_member_id_from_user(request.user)
            ),
            "can_edit": _can_edit_song(request.user, song_object),
        },
    )


def _normalize_posted_ids(values: list[str]) -> tuple[int, ...]:
    normalized: list[int] = []
    for value in values:
        try:
            parsed = int(str(value or "").strip())
        except (TypeError, ValueError):
            continue
        if parsed > 0 and parsed not in normalized:
            normalized.append(parsed)
    return tuple(normalized)


def _sync_song_reference_relations(
    song: Song, relation_model, id_field: str, selected_ids: tuple[int, ...]
) -> None:
    selected_set = set(selected_ids)
    existing_ids = set(
        relation_model.objects.filter(song_id=song.song_id).values_list(
            id_field, flat=True
        )
    )

    to_delete = existing_ids - selected_set
    if to_delete:
        relation_model.objects.filter(
            song_id=song.song_id, **{f"{id_field}__in": list(to_delete)}
        ).delete()

    to_create = selected_set - existing_ids
    if to_create:
        relation_model.objects.bulk_create(
            [relation_model(song=song, **{id_field: item_id}) for item_id in to_create]
        )


def _update_song_metadata_from_form(song: Song, request: HttpRequest) -> None:
    def normalize_link_type(raw_value: str | None) -> str:
        value = str(raw_value or "").strip().lower()
        if value in {
            SongLinkType.SCORE,
            SongLinkType.AUDIO,
            SongLinkType.YOUTUBE,
            SongLinkType.WEB,
            SongLinkType.INTERNAL,
        }:
            return value
        if value == LEGACY_LINK_TYPE_AUDIO_VIDEO:
            # Short-lived fallback for stale clients during rollout.
            return SongLinkType.AUDIO
        return SongLinkType.SCORE

    existing_links_by_value = {item.link: item for item in song.links.all()}
    consumed_targets: set[str] = set()

    with transaction.atomic():
        for index, existing in enumerate(song.links.all().order_by("link")):
            original_link = (
                request.POST.get(f"existing_{index}_original") or ""
            ).strip()
            current_link = (request.POST.get(f"existing_{index}_link") or "").strip()
            current_type = normalize_link_type(
                request.POST.get(f"existing_{index}_type")
            )
            delete_checked = _is_truthy(request.POST.get(f"existing_{index}_delete"))

            if not original_link:
                original_link = existing.link

            link_object = existing_links_by_value.get(original_link)
            if link_object is None:
                continue

            if delete_checked or not current_link:
                link_object.delete()
                existing_links_by_value.pop(original_link, None)
                continue

            if current_link in consumed_targets:
                link_object.delete()
                existing_links_by_value.pop(original_link, None)
                continue

            if current_link == original_link:
                if link_object.type != current_type:
                    link_object.type = current_type
                    link_object.save(update_fields=["type"])
                consumed_targets.add(current_link)
                continue

            if current_link in existing_links_by_value:
                link_object.delete()
                existing_links_by_value.pop(original_link, None)
                consumed_targets.add(current_link)
                continue

            SongLink.objects.create(
                song=song,
                link=current_link,
                type=current_type,
            )
            link_object.delete()
            existing_links_by_value.pop(original_link, None)
            existing_links_by_value[current_link] = SongLink(
                song=song, link=current_link, type=current_type
            )
            consumed_targets.add(current_link)

        new_link = (request.POST.get("new_link") or "").strip()
        new_type = normalize_link_type(request.POST.get("new_type"))
        if (
            new_link
            and new_link not in existing_links_by_value
            and new_link not in consumed_targets
        ):
            SongLink.objects.create(
                song=song,
                link=new_link,
                type=new_type,
            )

        _sync_song_reference_relations(
            song,
            SongGenre,
            "genre_id",
            _normalize_posted_ids(request.POST.getlist("genre_ids")),
        )
        _sync_song_reference_relations(
            song,
            SongBand,
            "band_id",
            _normalize_posted_ids(request.POST.getlist("band_ids")),
        )
        _sync_song_reference_relations(
            song,
            SongArtist,
            "artist_id",
            _normalize_posted_ids(request.POST.getlist("artist_ids")),
        )


def song_text(request: HttpRequest, song_id: int, mode: str) -> HttpResponse:
    try:
        render_mode = ChorusRenderMode(mode)
    except ValueError:
        raise Http404

    song = get_object_or_404(Song, song_id=song_id)
    if not _can_read_song(request.user, song):
        raise Http404

    render_settings = SongRenderSettings.from_language(
        getattr(request, "LANGUAGE_CODE", None)
    )
    text_artifacts = build_song_text_artifacts(song, settings=render_settings)
    if request.GET.get("format") == "plain":
        if request.GET.get("layout") == "popup-copy":
            return HttpResponse(
                render_song_popup_plain_text(
                    song,
                    render_mode,
                    settings=render_settings,
                ),
                content_type="text/plain; charset=utf-8",
            )
        return HttpResponse(
            render_song_text(
                song,
                render_mode,
                settings=render_settings,
                include_title=False,
            ),
            content_type="text/plain; charset=utf-8",
        )

    return render(
        request,
        "lyrics/lyrics.html",
        {
            **build_lyrics_page_context(
                page_title=build_song_full_title(song),
                share_url=build_request_share_url(request),
                songs=[
                    build_lyrics_song_entry(
                        song,
                        anchor_id=f"lyrics-song-{song.song_id}",
                        mode=render_mode,
                        settings=render_settings,
                    )
                ],
                animation_title="",
                drawer_title=build_song_full_title(song),
                drawer_link_url=reverse("song", args=[song.song_id]),
                drawer_link_label=build_song_full_title(song),
                is_animation_view=False,
            ),
            "song": song,
            "mode": mode,
            "title_complete": text_artifacts.full_title,
        },
    )


def song_text_popup(request: HttpRequest, song_id: int) -> JsonResponse:
    song = get_object_or_404(Song, song_id=song_id)
    if not _can_read_song(request.user, song):
        raise Http404

    render_settings = SongRenderSettings.from_language(
        getattr(request, "LANGUAGE_CODE", None)
    )
    blocks = _build_blocks_from_song(song)
    return JsonResponse(
        {
            "title": build_song_full_title_with_tags(song),
            "markdown": _build_preview_markdown(song, blocks, settings=render_settings),
        }
    )
