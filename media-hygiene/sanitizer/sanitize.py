#!/usr/bin/env python3
"""Deterministic, lossless Netflix-style Media Track & Subtitle Sanitizer for fleur.

Features:
- Lossless MKV header normalization via mkvpropedit (~50ms/file, zero re-encoding).
- Lossless MP4 metadata tagging via ffmpeg -c copy (only when und/spam detected).
- Hardlink safety guard (st_nlink > 1) so actively seeding torrents are never mutated.
- Resolves missing 'und' audio language tags from Radarr & Sonarr originalLanguage.
- Normalizes audio & embedded subtitle titles (wiping release-group spam while keeping
  Commentary, Atmos, SDH, Forced, Latin America / Spain / Brazil / Simplified / etc.).
- Fixes broken default / forced / hearing_impaired track flags.
- Normalizes external .srt files: detects language of untagged .srt files via lingua-py,
  strips RARBG numeric prefixes (.1.en.srt -> .en.srt), strips watermark ads, and reports
  orphaned subtitle files.
"""

import argparse
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger("media-sanitizer")

VIDEO_EXTS = {".mkv", ".mp4", ".m4v"}
SUB_EXTS = {".srt", ".ass", ".ssa", ".vtt"}

# ISO-639-2B (MKV/FFmpeg) <-> ISO-639-1 (Bazarr/Jellyfin external SRT) <-> Display Name
LANG_TABLE: List[Tuple[str, str, str, Tuple[str, ...]]] = [
    ("eng", "en", "English", ("en", "eng", "english")),
    ("fre", "fr", "French", ("fr", "fre", "fra", "french", "français", "francais")),
    ("spa", "es", "Spanish", ("es", "spa", "ea", "spl", "spanish", "español", "espanol")),
    ("por", "pt", "Portuguese", ("pt", "por", "pb", "pob", "portuguese", "português")),
    ("ita", "it", "Italian", ("it", "ita", "italian", "italiano")),
    ("ger", "de", "German", ("de", "ger", "deu", "german", "deutsch")),
    ("jpn", "ja", "Japanese", ("ja", "jp", "jpn", "japanese")),
    ("kor", "ko", "Korean", ("ko", "kor", "korean")),
    ("chi", "zh", "Chinese", ("zh", "chi", "zho", "zt", "zh-cn", "zh-tw", "chinese", "chinese simplified", "chinese traditional", "cantonese", "mandarin")),
    ("dut", "nl", "Dutch", ("nl", "dut", "nld", "dutch", "flemish")),
    ("pol", "pl", "Polish", ("pl", "pol", "polish")),
    ("swe", "sv", "Swedish", ("sv", "swe", "swedish")),
    ("dan", "da", "Danish", ("da", "dan", "danish")),
    ("fin", "fi", "Finnish", ("fi", "fin", "finnish")),
    ("nob", "no", "Norwegian", ("no", "nb", "nob", "nor", "norwegian")),
    ("rus", "ru", "Russian", ("ru", "rus", "russian")),
    ("ukr", "uk", "Ukrainian", ("uk", "ukr", "ukrainian")),
    ("ara", "ar", "Arabic", ("ar", "ara", "arabic")),
    ("heb", "he", "Hebrew", ("he", "iw", "heb", "hebrew")),
    ("hin", "hi", "Hindi", ("hi", "hin", "hindi")),
    ("tha", "th", "Thai", ("th", "tha", "thai")),
    ("tur", "tr", "Turkish", ("tr", "tur", "turkish")),
    ("gre", "el", "Greek", ("el", "gre", "ell", "greek")),
    ("rum", "ro", "Romanian", ("ro", "rum", "ron", "romanian")),
    ("cze", "cs", "Czech", ("cs", "cz", "cze", "ces", "czech")),
    ("hun", "hu", "Hungarian", ("hu", "hun", "hungarian")),
    ("bul", "bg", "Bulgarian", ("bg", "bul", "bulgarian")),
    ("hrv", "hr", "Croatian", ("hr", "hrv", "croatian")),
    ("srp", "sr", "Serbian", ("sr", "srp", "serbian")),
    ("slv", "sl", "Slovenian", ("sl", "slv", "slovenian")),
    ("slo", "sk", "Slovak", ("sk", "slo", "slk", "slovak")),
    ("ind", "id", "Indonesian", ("id", "ind", "indonesian")),
    ("may", "ms", "Malay", ("ms", "may", "msa", "malay")),
    ("vie", "vi", "Vietnamese", ("vi", "vie", "vietnamese")),
    ("est", "et", "Estonian", ("et", "est", "estonian")),
    ("lav", "lv", "Latvian", ("lv", "lav", "latvian")),
    ("lit", "lt", "Lithuanian", ("lt", "lit", "lithuanian")),
    ("ice", "is", "Icelandic", ("is", "ice", "isl", "icelandic")),
    ("per", "fa", "Persian", ("fa", "per", "fas", "persian", "farsi")),
    ("cat", "ca", "Catalan", ("ca", "cat", "catalan")),
    ("baq", "eu", "Basque", ("eu", "baq", "eus", "basque")),
    ("glg", "gl", "Galician", ("gl", "glg", "galician")),
    ("fil", "tl", "Filipino", ("tl", "fil", "tagalog", "filipino")),
    ("tam", "ta", "Tamil", ("ta", "tam", "tamil")),
    ("tel", "te", "Telugu", ("te", "tel", "telugu")),
    ("mac", "mk", "Macedonian", ("mk", "mac", "mkd", "macedonian")),
]

ISO2B_BY_ALIAS: Dict[str, str] = {}
ISO1_BY_ISO2B: Dict[str, str] = {}
NAME_BY_ISO2B: Dict[str, str] = {}
ISO2B_BY_ISO1: Dict[str, str] = {}
for _iso2b, _iso1, _name, _aliases in LANG_TABLE:
    ISO1_BY_ISO2B[_iso2b] = _iso1
    NAME_BY_ISO2B[_iso2b] = _name
    ISO2B_BY_ISO1[_iso1] = _iso2b
    for _a in _aliases:
        ISO2B_BY_ALIAS[_a.lower()] = _iso2b


def normalize_lang_2b(raw: Optional[str]) -> str:
    if not raw:
        return "und"
    key = raw.strip().lower()
    if key in ("", "und", "unknown", "none", "null"):
        return "und"
    return ISO2B_BY_ALIAS.get(key, key if len(key) == 3 else "und")


def iso2b_to_iso1(iso2b: str) -> Optional[str]:
    return ISO1_BY_ISO2B.get(normalize_lang_2b(iso2b))


def lang_display_name(iso2b: str) -> str:
    code = normalize_lang_2b(iso2b)
    return NAME_BY_ISO2B.get(code, code.upper() if code != "und" else "Unknown")


COMMENTARY_RE = re.compile(
    r"\b(commentary|audiobook|isolated\s+score|audio\s+description|descriptive|visual\s+impairment|director['’]?s?\s+comment)\b",
    re.I,
)
FORCED_RE = re.compile(r"\b(forced|foreign\s+only|foreign\s+parts)\b", re.I)
SIGNS_RE = re.compile(r"\b(songs?\s*(?:&|and|\+)\s*signs?|signs?\s*(?:&|and|\+)\s*songs?)\b", re.I)
SDH_RE = re.compile(r"\b(sdh|hi|cc|hearing\s*impaired|closed\s*caption|sourds?\s+et\s+malentendants?)\b", re.I)

# Spam / ad cues in external .srt files
SRT_AD_RE = re.compile(
    r"(downloaded\s+from\s+(?:yify|yts|opensubtitles|subscene|addic7ed)|"
    r"opensubtitles\.(?:org|com)|"
    r"yifysubtitles\.[a-z]+|"
    r"subtitles?\s+by\s+[^\n]{0,40}(?:opensubtitles|addic7ed|subscene|yify|yts|explosiveskull|subdl)|"
    r"sync(?:ed)?\s+and\s+correct(?:ed|ions)\s+by|"
    r"support\s+us\s+and\s+become\s+vip|"
    r"advertise\s+your\s+product\s+or\s+brand\s+here|"
    r"www\.(?:opensubtitles|addic7ed|subscene|yifysubtitles|tvsubtitles)\.[a-z]+)",
    re.I,
)

# Known spam / garbage container track titles (especially in MP4s)
MP4_SPAM_TITLE_RE = re.compile(
    r"(GPAC\s+ISO|GalaxyRG|GalaxyTV|Crazy4TV|Encoded\s+by|YTS|YIFY|Erai-raws|IsoMedia|SoundHandler|VideoHandler)",
    re.I,
)

# Hearing-impaired cues inside SRT text (sound effects in brackets/parens/music notes)
SRT_HI_CUE_RE = re.compile(r"(?:\[[A-Za-z][^\]]{2,35}\]|\([A-Za-z][^)]{2,35}\)|♪|♫)")


def clean_commentary_title(raw_title: str, lang_2b: str) -> str:
    t = re.sub(r"\s*\[[^\]]*(?:opus|aac|ac3|eac3|2\.0|5\.1|stereo|mono)[^\]]*\]", "", raw_title, flags=re.I)
    t = re.sub(r"\s*-\s*(?:MGM'?s?\s+release|GalaxyRG\w*|YTS\w*|BHDStudio|FLUX)\b.*$", "", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip(" -|")
    if len(t) > 90:
        t = t[:87].rstrip() + "..."
    if not t:
        return f"{lang_display_name(lang_2b)} (Commentary)"
    return t


def format_channels(channels: int, channel_layout: str) -> str:
    layout = (channel_layout or "").lower()
    if "7.1" in layout or channels >= 8:
        return "7.1"
    if "5.1" in layout or channels == 6:
        return "5.1"
    if "2.1" in layout or channels == 3:
        return "2.1"
    if "stereo" in layout or channels == 2:
        return "2.0"
    if "mono" in layout or channels == 1:
        return "1.0"
    return f"{channels}ch" if channels else ""


def build_audio_title(lang_2b: str, codec: str, channels: int, channel_layout: str, raw_title: str, profile: str = "") -> str:
    if raw_title and COMMENTARY_RE.search(raw_title):
        return clean_commentary_title(raw_title, lang_2b)

    lang_name = lang_display_name(lang_2b)
    ch = format_channels(channels, channel_layout)
    is_atmos = "atmos" in (raw_title or "").lower() or "atmos" in (profile or "").lower()

    if lang_2b == "und":
        return f"Audio ({ch})" if ch else ""

    parts = []
    if ch:
        parts.append(ch)
    if is_atmos:
        parts.append("Atmos")

    if parts:
        return f"{lang_name} ({' '.join(parts)})"
    return lang_name


def detect_sub_variant(lang_2b: str, raw_title: str) -> Optional[str]:
    t = (raw_title or "").lower()
    if not t:
        return None
    if SIGNS_RE.search(t):
        return "Songs & Signs"
    if lang_2b == "spa":
        if any(k in t for k in ("latin", "latam", "latino", "mex", "419", "america")):
            return "Latin America"
        if any(k in t for k in ("spain", "european", "castilian", "castellano", "es-es", "iberia")):
            return "Spain"
    elif lang_2b == "por":
        if any(k in t for k in ("brazil", "brasil", "pt-br", "br")):
            return "Brazil"
        if any(k in t for k in ("portugal", "european", "pt-pt", "iberia")):
            return "Portugal"
    elif lang_2b == "chi":
        if any(k in t for k in ("canton", "yue", "hong kong")):
            return "Cantonese"
        if any(k in t for k in ("simpl", "chs", "hans", "prc")):
            return "Simplified"
        if any(k in t for k in ("trad", "cht", "hant", "taiwan")):
            return "Traditional"
    elif lang_2b == "fre":
        if any(k in t for k in ("canada", "canadian", "vfq", "quebec", "fr-ca")):
            return "Canada"
        if any(k in t for k in ("european", "france", "vff", "fr-fr")):
            return "France"
    return None


def build_subtitle_title(lang_2b: str, raw_title: str, is_forced: bool, is_sdh: bool) -> str:
    lang_name = lang_display_name(lang_2b)
    variant = detect_sub_variant(lang_2b, raw_title)

    tags: List[str] = []
    if variant:
        tags.append(variant)
    if is_forced and variant != "Songs & Signs":
        tags.append("Forced")
    if is_sdh:
        tags.append("SDH")

    if lang_2b == "und":
        return " ".join(tags) if tags else ""
    if tags:
        return f"{lang_name} ({', '.join(tags)})"
    return lang_name


def audio_quality_rank(stream: Dict[str, Any]) -> Tuple[int, int, int]:
    codec = (stream.get("codec_name") or "").lower()
    profile = (stream.get("profile") or "").lower()
    title = (stream.get("tags") or {}).get("title", "") or ""
    channels = int(stream.get("channels") or 0)
    is_atmos = 1 if ("atmos" in profile or "atmos" in title.lower()) else 0

    codec_tier = {
        "truehd": 6,
        "dts": 5,
        "flac": 5,
        "eac3": 4,
        "ac3": 3,
        "opus": 3,
        "aac": 2,
        "mp3": 1,
    }.get(codec, 1)
    return (is_atmos, channels, codec_tier)


def choose_default_audio_index(audio_streams: List[Dict[str, Any]], orig_lang_2b: str) -> Optional[int]:
    """Return 0-based index within audio_streams that should be default=1."""
    if not audio_streams:
        return None
    non_comm = [
        (i, s)
        for i, s in enumerate(audio_streams)
        if not COMMENTARY_RE.search((s.get("tags") or {}).get("title", "") or "")
    ]
    candidates = non_comm if non_comm else list(enumerate(audio_streams))

    if orig_lang_2b and orig_lang_2b != "und":
        matching = [
            (i, s)
            for i, s in candidates
            if normalize_lang_2b((s.get("tags") or {}).get("language")) == orig_lang_2b
        ]
        if matching:
            candidates = matching

    best_i, _ = max(candidates, key=lambda pair: audio_quality_rank(pair[1]))
    return best_i


@dataclass
class TrackPlan:
    track_type: str  # "a" or "s"
    type_ordinal: int  # 1-based within track type (for mkvpropedit track:a1 / track:s1)
    stream_index: int  # global ffprobe stream index
    old_lang: str
    new_lang: str
    old_title: str
    new_title: str
    old_default: int
    new_default: int
    old_forced: int
    new_forced: int
    old_hi: int
    new_hi: int

    @property
    def changed(self) -> bool:
        return (
            self.old_lang != self.new_lang
            or self.old_title != self.new_title
            or self.old_default != self.new_default
            or self.old_forced != self.new_forced
            or self.old_hi != self.new_hi
        )


def plan_container_tracks(streams: List[Dict[str, Any]], orig_lang_2b: str) -> List[TrackPlan]:
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    sub_streams = [s for s in streams if s.get("codec_type") == "subtitle"]

    # First resolve languages for audio streams so default selection sees fixed single-audio und
    resolved_audio_langs: List[str] = []
    for s in audio_streams:
        raw_lang = (s.get("tags") or {}).get("language")
        norm = normalize_lang_2b(raw_lang)
        if norm == "und" and len(audio_streams) == 1 and orig_lang_2b != "und":
            norm = orig_lang_2b
        resolved_audio_langs.append(norm)

    # Temporarily overlay resolved language for default selection
    audio_for_choice = []
    for s, rl in zip(audio_streams, resolved_audio_langs):
        copy_s = dict(s)
        tags = dict(s.get("tags") or {})
        tags["language"] = rl
        copy_s["tags"] = tags
        audio_for_choice.append(copy_s)

    default_audio_pos = choose_default_audio_index(audio_for_choice, orig_lang_2b)

    plans: List[TrackPlan] = []
    for idx, (s, new_lang) in enumerate(zip(audio_streams, resolved_audio_langs)):
        tags = s.get("tags") or {}
        disp = s.get("disposition") or {}
        old_lang = (tags.get("language") or "und").strip().lower() or "und"
        old_title = tags.get("title") or ""
        new_title = build_audio_title(
            new_lang,
            s.get("codec_name") or "",
            int(s.get("channels") or 0),
            s.get("channel_layout") or "",
            old_title,
            s.get("profile") or "",
        )
        old_default = int(bool(disp.get("default")))
        new_default = 1 if idx == default_audio_pos else 0
        old_forced = int(bool(disp.get("forced")))
        old_hi = int(bool(disp.get("hearing_impaired")))

        plans.append(
            TrackPlan(
                track_type="a",
                type_ordinal=idx + 1,
                stream_index=int(s.get("index", idx)),
                old_lang=old_lang,
                new_lang=new_lang,
                old_title=old_title,
                new_title=new_title,
                old_default=old_default,
                new_default=new_default,
                old_forced=old_forced,
                new_forced=old_forced,
                old_hi=old_hi,
                new_hi=old_hi,
            )
        )

    for idx, s in enumerate(sub_streams):
        tags = s.get("tags") or {}
        disp = s.get("disposition") or {}
        old_lang = (tags.get("language") or "und").strip().lower() or "und"
        new_lang = normalize_lang_2b(old_lang)
        old_title = tags.get("title") or ""
        old_default = int(bool(disp.get("default")))
        old_forced = int(bool(disp.get("forced")))
        old_hi = int(bool(disp.get("hearing_impaired")))

        is_forced = bool(old_forced or FORCED_RE.search(old_title) or SIGNS_RE.search(old_title))
        is_sdh = bool(old_hi or SDH_RE.search(old_title))
        new_title = build_subtitle_title(new_lang, old_title, is_forced=is_forced, is_sdh=is_sdh)

        # Never force a random full subtitle track as default; Jellyfin Smart mode handles it.
        new_default = 0
        new_forced = 1 if is_forced else 0
        new_hi = 1 if is_sdh else 0

        plans.append(
            TrackPlan(
                track_type="s",
                type_ordinal=idx + 1,
                stream_index=int(s.get("index", idx)),
                old_lang=old_lang,
                new_lang=new_lang,
                old_title=old_title,
                new_title=new_title,
                old_default=old_default,
                new_default=new_default,
                old_forced=old_forced,
                new_forced=new_forced,
                old_hi=old_hi,
                new_hi=new_hi,
            )
        )

    return plans


# --------------------------------------------------------------------------- Language detection for .srt
_LINGUA_DETECTOR = None


def _get_lingua_detector():
    global _LINGUA_DETECTOR
    if _LINGUA_DETECTOR is not None:
        return _LINGUA_DETECTOR
    try:
        from lingua import Language, LanguageDetectorBuilder

        langs = [
            Language.ENGLISH,
            Language.FRENCH,
            Language.SPANISH,
            Language.PORTUGUESE,
            Language.ITALIAN,
            Language.GERMAN,
            Language.DUTCH,
            Language.POLISH,
            Language.SWEDISH,
            Language.DANISH,
            Language.FINNISH,
            Language.BOKMAL,
            Language.RUSSIAN,
            Language.UKRAINIAN,
            Language.ARABIC,
            Language.HEBREW,
            Language.HINDI,
            Language.THAI,
            Language.TURKISH,
            Language.GREEK,
            Language.ROMANIAN,
            Language.CZECH,
            Language.HUNGARIAN,
            Language.BULGARIAN,
            Language.CROATIAN,
            Language.SERBIAN,
            Language.SLOVENE,
            Language.SLOVAK,
            Language.INDONESIAN,
            Language.MALAY,
            Language.VIETNAMESE,
            Language.ESTONIAN,
            Language.LATVIAN,
            Language.LITHUANIAN,
            Language.ICELANDIC,
            Language.PERSIAN,
            Language.CATALAN,
            Language.BASQUE,
            Language.TAGALOG,
            Language.JAPANESE,
            Language.KOREAN,
            Language.CHINESE,
        ]
        _LINGUA_DETECTOR = LanguageDetectorBuilder.from_languages(*langs).with_minimum_relative_distance(0.15).build()
        return _LINGUA_DETECTOR
    except ImportError:
        return None


def extract_srt_dialogue(srt_text: str, max_chars: int = 8000) -> str:
    lines: List[str] = []
    total = 0
    for raw in srt_text.splitlines():
        s = raw.strip()
        if not s or s.isdigit() or "-->" in s:
            continue
        s = re.sub(r"<[^>]+>", "", s)
        s = re.sub(r"\{[^}]+\}", "", s)
        s = s.strip()
        if not s or SRT_AD_RE.search(s):
            continue
        lines.append(s)
        total += len(s)
        if total >= max_chars:
            break
    return "\n".join(lines)


def detect_srt_language_iso1(srt_text: str) -> Optional[str]:
    dialogue = extract_srt_dialogue(srt_text)
    if len(dialogue) < 40:
        return None
    det = _get_lingua_detector()
    if det is None:
        return None
    lang = det.detect_language_of(dialogue)
    if lang is None:
        return None
    code = lang.iso_code_639_1.name.lower()
    if code == "nb":
        return "no"
    return code


def detect_srt_is_hi(srt_text: str) -> bool:
    dialogue = extract_srt_dialogue(srt_text, max_chars=20000)
    lines = [l for l in dialogue.splitlines() if l]
    if len(lines) < 20:
        return False
    hits = sum(1 for l in lines if SRT_HI_CUE_RE.search(l))
    return hits >= 8 and (hits / len(lines)) >= 0.04


def strip_srt_ads(srt_text: str) -> Tuple[str, int]:
    """Remove watermark/ad subtitle blocks cleanly and renumber cues."""
    normalized = srt_text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    blocks = re.split(r"\n{2,}", normalized.strip())
    kept: List[str] = []
    removed = 0
    for blk in blocks:
        lines = blk.split("\n")
        if len(lines) >= 2 and "-->" in lines[1]:
            body = "\n".join(lines[2:])
            if SRT_AD_RE.search(body):
                removed += 1
                continue
            kept.append("\n".join(lines[1:]))
        elif len(lines) >= 1 and "-->" in lines[0]:
            body = "\n".join(lines[1:])
            if SRT_AD_RE.search(body):
                removed += 1
                continue
            kept.append("\n".join(lines))
        else:
            # Non-standard fragment; keep only if not an ad
            if SRT_AD_RE.search(blk):
                removed += 1
                continue
            if blk.strip():
                kept.append(blk)

    if removed == 0:
        return srt_text, 0

    rebuilt = []
    for idx, content in enumerate(kept, 1):
        rebuilt.append(f"{idx}\n{content}")
    return "\n\n".join(rebuilt) + "\n", removed


def read_text_tolerant(path: str) -> str:
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_external_srt_suffix(suffix_tokens: List[str]) -> Tuple[Optional[str], bool, bool, bool]:
    """Parse tokens after video stem (excluding .srt).
    Returns (iso1_lang, is_forced, is_hi, has_numeric_junk).
    Note: 'hi' is ISO-639-1 for Hindi when it is the only language token (e.g. '.hi.srt'),
    and Hearing Impaired when paired with another language (e.g. '.en.hi.srt').
    """
    lang: Optional[str] = None
    is_forced = False
    is_hi = False
    has_junk = False
    saw_hi_token = False

    for tok in suffix_tokens:
        t = tok.strip().lower()
        if not t:
            continue
        if t.isdigit():
            has_junk = True
            continue
        if t in ("forced", "foreign"):
            is_forced = True
            continue
        if t in ("sdh", "cc"):
            is_hi = True
            continue
        if t == "hi":
            saw_hi_token = True
            continue
        if t in ("default", "alt"):
            continue
        iso2b = normalize_lang_2b(t)
        if iso2b != "und":
            iso1 = iso2b_to_iso1(iso2b)
            if iso1:
                lang = iso1
                continue
        # Unknown token
        has_junk = True

    if saw_hi_token:
        if lang is not None:
            is_hi = True
        else:
            lang = "hi"

    return lang, is_forced, is_hi, has_junk


def build_clean_srt_name(video_stem: str, iso1: str, is_forced: bool, is_hi: bool, ext: str = ".srt") -> str:
    parts = [video_stem, iso1]
    if is_forced:
        parts.append("forced")
    if is_hi:
        parts.append("hi")
    return ".".join(parts) + ext


# --------------------------------------------------------------------------- Radarr / Sonarr lookup
def normalize_media_path(path: str) -> str:
    """Map unified /data/{tv,movies} paths from *Arr containers to /tv and /movies."""
    norm = os.path.normpath(path)
    for prefix, target in (("/data/movies", "/movies"), ("/data/tv", "/tv")):
        if norm == prefix or norm.startswith(prefix + "/"):
            return target + norm[len(prefix):]
    return norm


def fetch_arr_language_map(
    radarr_url: str,
    radarr_key: str,
    sonarr_url: str,
    sonarr_key: str,
) -> Dict[str, str]:
    """Build folder-path -> originalLanguage ISO-639-2B map from Radarr and Sonarr."""
    mapping: Dict[str, str] = {}

    def _get(url: str, key: str) -> Any:
        req = urllib.request.Request(url, headers={"X-Api-Key": key})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode())

    if radarr_url and radarr_key:
        try:
            movies = _get(f"{radarr_url.rstrip('/')}/api/v3/movie", radarr_key)
            for m in movies:
                p = m.get("path")
                ol = (m.get("originalLanguage") or {}).get("name")
                if p and ol:
                    lang = normalize_lang_2b(ol)
                    mapping[os.path.normpath(p)] = lang
                    mapping[normalize_media_path(p)] = lang
        except Exception as e:
            log.warning("Radarr originalLanguage fetch failed: %s", e)

    if sonarr_url and sonarr_key:
        try:
            series = _get(f"{sonarr_url.rstrip('/')}/api/v3/series", sonarr_key)
            for s in series:
                p = s.get("path")
                ol = (s.get("originalLanguage") or {}).get("name")
                if p and ol:
                    lang = normalize_lang_2b(ol)
                    mapping[os.path.normpath(p)] = lang
                    mapping[normalize_media_path(p)] = lang
        except Exception as e:
            log.warning("Sonarr originalLanguage fetch failed: %s", e)

    return mapping


def lookup_original_language(file_path: str, lang_map: Dict[str, str]) -> str:
    cur = os.path.normpath(os.path.dirname(file_path))
    for _ in range(4):
        if cur in lang_map:
            return lang_map[cur]
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return "und"


# --------------------------------------------------------------------------- Container execution
def ffprobe_streams(file_path: str) -> List[Dict[str, Any]]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=index,codec_type,codec_name,profile,channels,channel_layout:stream_tags=language,title:stream_disposition=default,forced,hearing_impaired",
        "-of",
        "json",
        file_path,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed ({r.returncode}): {r.stderr.strip()[:200]}")
    data = json.loads(r.stdout)
    return data.get("streams", [])


def build_mkvpropedit_args(file_path: str, plans: List[TrackPlan]) -> List[str]:
    args = ["mkvpropedit", file_path]
    for p in plans:
        if not p.changed:
            continue
        args.extend(["--edit", f"track:{p.track_type}{p.type_ordinal}"])
        if p.old_lang != p.new_lang:
            args.extend(["--set", f"language={p.new_lang}"])
        if p.old_title != p.new_title:
            args.extend(["--set", f"name={p.new_title}"])
        if p.old_default != p.new_default:
            args.extend(["--set", f"flag-default={p.new_default}"])
        if p.old_forced != p.new_forced:
            args.extend(["--set", f"flag-forced={p.new_forced}"])
        if p.old_hi != p.new_hi:
            args.extend(["--set", f"flag-hearing-impaired={p.new_hi}"])
    return args


def mp4_needs_rewrite(plans: List[TrackPlan]) -> bool:
    for p in plans:
        if p.old_lang != p.new_lang and p.new_lang != "und":
            return True
        if p.old_title and MP4_SPAM_TITLE_RE.search(p.old_title):
            return True
    return False


def apply_mp4_metadata(file_path: str, plans: List[TrackPlan]) -> None:
    """Lossless MP4 metadata rewrite using ffmpeg -c copy + atomic replace."""
    orig_streams = ffprobe_streams(file_path)
    orig_count = len(orig_streams)
    dir_name = os.path.dirname(file_path)
    base_name = os.path.basename(file_path)
    fd, tmp_path = tempfile.mkstemp(prefix=".sanitize_", suffix="_" + base_name, dir=dir_name)
    os.close(fd)
    try:
        cmd = ["ffmpeg", "-v", "error", "-y", "-i", file_path, "-map", "0", "-c", "copy", "-movflags", "+faststart"]
        for p in plans:
            spec = f"s:{p.track_type}:{p.type_ordinal - 1}"
            if p.new_lang and p.new_lang != "und":
                cmd.extend([f"-metadata:{spec}", f"language={p.new_lang}"])
            cmd.extend([f"-metadata:{spec}", f"title={p.new_title}"])
            cmd.extend([f"-metadata:{spec}", "handler_name="])
        cmd.append(tmp_path)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError(f"ffmpeg mp4 rewrite failed: {r.stderr.strip()[:200]}")

        new_streams = ffprobe_streams(tmp_path)
        if len(new_streams) != orig_count:
            raise RuntimeError(f"stream count mismatch after mp4 rewrite ({len(new_streams)} != {orig_count})")

        st = os.stat(file_path)
        os.chmod(tmp_path, st.st_mode)
        os.replace(tmp_path, file_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def sanitize_external_srts_for_video(video_path: str, apply: bool) -> List[Dict[str, Any]]:
    actions: List[Dict[str, Any]] = []
    directory = os.path.dirname(video_path)
    stem = os.path.splitext(os.path.basename(video_path))[0]

    try:
        entries = sorted(os.listdir(directory))
    except OSError:
        return actions

    for fn in entries:
        ext = os.path.splitext(fn)[1].lower()
        if ext != ".srt":
            continue
        f_stem = os.path.splitext(fn)[0]
        if f_stem == stem:
            suffix_tokens: List[str] = []
        elif f_stem.startswith(stem + "."):
            suffix_tokens = f_stem[len(stem) + 1 :].split(".")
        else:
            continue

        src_path = os.path.join(directory, fn)
        try:
            text = read_text_tolerant(src_path)
        except OSError as e:
            actions.append({"file": src_path, "action": "error", "detail": str(e)})
            continue

        # 1. Strip watermark ads
        cleaned_text, ads_removed = strip_srt_ads(text)
        if ads_removed > 0:
            actions.append({"file": fn, "action": "strip_ads", "removed_cues": ads_removed})
            if apply:
                with open(src_path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(cleaned_text)
            text = cleaned_text

        # 2. Check filename suffix tokens
        lang, is_forced, is_hi, has_junk = parse_external_srt_suffix(suffix_tokens)
        needs_rename = False

        if lang is None:
            detected = detect_srt_language_iso1(text)
            if detected:
                lang = detected
                if not is_hi and detect_srt_is_hi(text):
                    is_hi = True
                needs_rename = True
            else:
                actions.append({"file": fn, "action": "unidentified_srt", "detail": "could not detect language"})
                continue
        elif has_junk:
            needs_rename = True

        if not needs_rename:
            continue

        target_name = build_clean_srt_name(stem, lang, is_forced=is_forced, is_hi=is_hi, ext=".srt")
        if target_name == fn:
            continue

        target_path = os.path.join(directory, target_name)
        if os.path.exists(target_path):
            # Compare against existing target: if near-identical or smaller/duplicate, delete numbered copy
            src_hash = hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()
            tgt_text = read_text_tolerant(target_path)
            tgt_hash = hashlib.sha256(tgt_text.encode("utf-8", errors="ignore")).hexdigest()
            if src_hash == tgt_hash or abs(len(text) - len(tgt_text)) <= max(200, int(0.05 * len(tgt_text))):
                actions.append({"file": fn, "action": "remove_duplicate_srt", "duplicate_of": target_name})
                if apply:
                    os.unlink(src_path)
            else:
                # Distinct track (e.g. HI vs normal or alternate translation)
                if not is_hi and detect_srt_is_hi(text):
                    alt_name = build_clean_srt_name(stem, lang, is_forced=is_forced, is_hi=True, ext=".srt")
                else:
                    alt_name = f"{stem}.{lang}.alt.srt"
                alt_path = os.path.join(directory, alt_name)
                if alt_name != fn and not os.path.exists(alt_path):
                    actions.append({"file": fn, "action": "rename_srt", "target": alt_name})
                    if apply:
                        os.replace(src_path, alt_path)
                else:
                    actions.append({"file": fn, "action": "remove_duplicate_srt", "duplicate_of": target_name})
                    if apply:
                        os.unlink(src_path)
        else:
            actions.append({"file": fn, "action": "rename_srt", "target": target_name})
            if apply:
                os.replace(src_path, target_path)

    return actions


def sanitize_file(
    video_path: str,
    lang_map: Dict[str, str],
    apply: bool = False,
    allow_mp4_rewrite: bool = True,
) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "path": video_path,
        "container_changes": [],
        "srt_changes": [],
        "status": "ok",
    }

    ext = os.path.splitext(video_path)[1].lower()
    if ext not in VIDEO_EXTS or not os.path.isfile(video_path):
        result["status"] = "skipped_not_video"
        return result

    # 1. External SRTs first (safe even if video is hardlinked)
    result["srt_changes"] = sanitize_external_srts_for_video(video_path, apply=apply)

    # 2. Container track metadata
    try:
        st = os.stat(video_path)
    except OSError as e:
        result["status"] = f"error_stat: {e}"
        return result

    if st.st_nlink > 1:
        result["status"] = "skipped_hardlink"
        return result

    try:
        streams = ffprobe_streams(video_path)
    except Exception as e:
        result["status"] = f"error_ffprobe: {e}"
        return result

    orig_lang = lookup_original_language(video_path, lang_map)
    plans = plan_container_tracks(streams, orig_lang)
    changed = [p for p in plans if p.changed]

    if not changed:
        return result

    if ext == ".mkv":
        for p in changed:
            result["container_changes"].append(
                {
                    "track": f"{p.track_type}{p.type_ordinal}",
                    "lang": f"{p.old_lang}->{p.new_lang}" if p.old_lang != p.new_lang else p.new_lang,
                    "title": f"{p.old_title!r}->{p.new_title!r}" if p.old_title != p.new_title else p.new_title,
                    "flags": f"def:{p.old_default}->{p.new_default},frc:{p.old_forced}->{p.new_forced},hi:{p.old_hi}->{p.new_hi}",
                }
            )
        if apply:
            cmd = build_mkvpropedit_args(video_path, changed)
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                result["status"] = f"error_mkvpropedit: {(r.stderr or r.stdout).strip()[:200]}"
    elif ext in (".mp4", ".m4v") and allow_mp4_rewrite:
        if mp4_needs_rewrite(plans):
            for p in changed:
                if p.old_lang != p.new_lang or (p.old_title and MP4_SPAM_TITLE_RE.search(p.old_title)):
                    result["container_changes"].append(
                        {
                            "track": f"{p.track_type}{p.type_ordinal}",
                            "lang": f"{p.old_lang}->{p.new_lang}",
                            "title": f"{p.old_title!r}->{p.new_title!r}",
                        }
                    )
            if apply:
                try:
                    apply_mp4_metadata(video_path, plans)
                except Exception as e:
                    result["status"] = f"error_mp4: {e}"

    return result


def trigger_jellyfin_refresh(jf_url: str, jf_key: str) -> bool:
    if not jf_url or not jf_key:
        return False
    try:
        req = urllib.request.Request(
            f"{jf_url.rstrip('/')}/Library/Refresh",
            method="POST",
            headers={"Authorization": f'MediaBrowser Token="{jf_key}"'},
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            return 200 <= r.status < 300
    except Exception as e:
        log.warning("Jellyfin refresh failed: %s", e)
        return False


def walk_and_sanitize(
    roots: List[str],
    lang_map: Dict[str, str],
    apply: bool = False,
    limit: int = 0,
    allow_mp4_rewrite: bool = True,
    match_substring: str = "",
) -> Dict[str, Any]:
    stats = Counter()
    samples: List[Dict[str, Any]] = []
    orphans: List[str] = []
    processed = 0

    for root_dir in roots:
        if not os.path.isdir(root_dir):
            continue
        for dirpath, _, filenames in os.walk(root_dir):
            vids = sorted(f for f in filenames if os.path.splitext(f)[1].lower() in VIDEO_EXTS)
            vid_stems = {os.path.splitext(v)[0] for v in vids}

            # Detect orphaned SRTs
            for fn in filenames:
                if os.path.splitext(fn)[1].lower() == ".srt":
                    s = os.path.splitext(fn)[0]
                    if not any(s == vs or s.startswith(vs + ".") for vs in vid_stems):
                        orphans.append(os.path.join(dirpath, fn))

            for v in vids:
                fp = os.path.join(dirpath, v)
                if match_substring and match_substring.lower() not in fp.lower():
                    continue
                res = sanitize_file(fp, lang_map, apply=apply, allow_mp4_rewrite=allow_mp4_rewrite)
                processed += 1
                stats["scanned"] += 1
                if res["status"] != "ok":
                    stats[res["status"].split(":")[0]] += 1
                if res["container_changes"]:
                    stats["container_modified"] += 1
                if res["srt_changes"]:
                    stats["srt_modified"] += len(res["srt_changes"])
                if (res["container_changes"] or res["srt_changes"] or res["status"] != "ok") and len(samples) < 40:
                    samples.append(res)
                if limit and processed >= limit:
                    return {"stats": dict(stats), "orphans_count": len(orphans), "orphans_sample": orphans[:20], "samples": samples}

    return {"stats": dict(stats), "orphans_count": len(orphans), "orphans_sample": orphans[:20], "samples": samples}


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(description="Fleur Media Track & Subtitle Sanitizer")
    p.add_argument("paths", nargs="*", default=["/movies", "/tv"], help="Directories or files to sanitize")
    p.add_argument("--apply", action="store_true", help="Apply changes (default is dry-run)")
    p.add_argument("--limit", type=int, default=0, help="Stop after N video files")
    p.add_argument("--match", default="", help="Only process paths containing this substring")
    p.add_argument("--skip-mp4", action="store_true", help="Do not rewrite MP4 metadata")
    p.add_argument("--refresh-jellyfin", action="store_true", help="Trigger Jellyfin library refresh after --apply")
    p.add_argument("--json-out", default="", help="Write detailed JSON report to file")
    args = p.parse_args()

    lang_map = fetch_arr_language_map(
        os.environ.get("RADARR_URL", ""),
        os.environ.get("RADARR_API_KEY", ""),
        os.environ.get("SONARR_URL", ""),
        os.environ.get("SONARR_API_KEY", ""),
    )
    log.info("Loaded %d originalLanguage entries from Radarr/Sonarr", len(lang_map))

    if len(args.paths) == 1 and os.path.isfile(args.paths[0]):
        report = sanitize_file(args.paths[0], lang_map, apply=args.apply, allow_mp4_rewrite=not args.skip_mp4)
    else:
        report = walk_and_sanitize(
            args.paths,
            lang_map,
            apply=args.apply,
            limit=args.limit,
            allow_mp4_rewrite=not args.skip_mp4,
            match_substring=args.match,
        )

    if args.apply and args.refresh_jellyfin:
        ok = trigger_jellyfin_refresh(os.environ.get("JELLYFIN_URL", ""), os.environ.get("JELLYFIN_API_KEY", ""))
        log.info("Jellyfin refresh triggered: %s", ok)

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
