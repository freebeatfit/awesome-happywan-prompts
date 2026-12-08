#!/usr/bin/env python3
import json
import re
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
RAW = "https://raw.githubusercontent.com/"
FX = "https://api.fxtwitter.com/status/"
MAX_PREVIEW_BYTES = 60_000
ID_RE = re.compile(r"^[a-z0-9-]{1,64}$")
POST_PATH = re.compile(r"/([A-Za-z0-9_]{1,15})/status/([0-9]+)(?:/.*)?")
EAST_ASIAN = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
PROMPT_HEADER = re.compile(
    r"(?im)^[ \t]*(?:\*\*)?(?:(?:here(?:'s|’s| is) the |video |full )?prompts?(?:[ \t]+(?:below|here))?|提示[词詞]|プロンプト|프롬프트|---+[ \t]*prompt[ \t]*---+)"
    r"[ \t]*(?:\*\*)?(?:[!👇⬇↓️：:—–-]+[ \t]*(?:\*\*)?[ \t]*|$)"
)
REFS = re.compile(
    r"(?i)(?:@\s*(?:image|图|画像|video|audio|img|GRANNY|REAPER)|[<\[{]+(?:image|img|video|audio|mixed)[ _]*\d"
    r"|\b(?:image|figure|video|audio|clip|photo|reference)[ _]*\d+\b"
    r"|\b(?:reference|uploaded|provided|character sheet|from the image|reference locks?)\b|参考(?:图|视频|音频)|图\d|画像\d)"
)
IMAGE_START = re.compile(r"(?i)\b(?:start(?:ing)?|first|opening) frame\b|首帧|ファーストフレーム")
OTHER_REFERENCE = re.compile(r"(?i)@(?:video|audio)|\b(?:reference|uploaded) (?:video|audio)\b|参考(?:视频|音频)")
EDIT_RE = re.compile(
    r"(?i)\b(?:replace the .* in video|turn video \d|convert the .* scene to|edit video \d|extend video \d|continue video \d)\b"
    r"|视频编辑|替换原视频"
)
WEB_LINK = re.compile(r"(?i)(?:https?://\S+|(?<![A-Za-z0-9_])www\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
PRODUCT_PROMO = re.compile(
    r"(?i)\b(?:higgsfield|beatapi|apimodels|apiko|pollo\.ai|wavespeed|runwayml|pika\.art|kie\.ai|openart|seaart|freepik|dreamina|topview|picsart|renoise|muapi|varg\.ai)\b"
)
# The mapping is between the categories used by the sources and the categories in this gallery.
CATEGORIES = {
    "music-videos": ("music-video", "music-videos", "music-dance", "dance"),
    "action": ("action", "action-vfx", "scifi", "gameplay", "blender-previs"),
    "short-films": (
        "short-films", "short-film", "cinematic", "45s-long-form", "long-take",
        "multi-shot-storytelling", "stories-and-characters", "horror",
    ),
    "animation": ("animation", "anime", "cinematic-animation", "fantasy"),
    "ads-fashion": ("advertising", "ad", "fashion", "product-commercials", "ads-and-commerce"),
    "dialogue-comedy": ("dialogue", "dialogue-lip-sync", "dialogue-comedy", "dialogue-animation-mv", "comedy"),
    "everyday-life": ("everyday", "documentary-lifestyle", "vlog", "sfx-ambience"),
    "camera-effects": (
        "visual", "reference-edit-extend", "omni-reference", "camera-and-editing",
        "reference-control", "style-physics-and-audio", "showcase", "comparison",
        "model-comparisons", "vs-seedance-benchmarks", "simulation",
    ),
    "more": (),
}
CATEGORY_BY_SOURCE = {source: category for category, keys in CATEGORIES.items() for source in keys}
LANGUAGES = {"zh": "zh-CN", "zh-cn": "zh-CN"}
MODES = {"t2v": "t2v", "i2v": "i2v", "omni-ref": "reference", "reference": "reference", "r2v": "reference", "edit": "edit", "extend": "edit"}
RATIOS = {(21, 9): "21:9", (16, 9): "16:9", (4, 3): "4:3", (1, 1): "1:1", (3, 4): "3:4", (9, 16): "9:16"}


@dataclass(frozen=True)
class Candidate:
    post_url: str
    creator: str
    title: str
    category: str
    prompt: str = ""
    mode: str = ""
    language: str = ""
    from_post_text: bool = False
    media_hint: str = ""


def request_bytes(url, limit=5_000_000, retries=3):
    request = Request(url, headers={"User-Agent": "awesome-happywan-prompts/1.0"})
    for attempt in range(retries):
        try:
            with urlopen(request, timeout=25) as response:
                return response.read(limit)
        except HTTPError as error:
            if 400 <= error.code < 500 or attempt == retries - 1:
                raise
            time.sleep(0.5 * (attempt + 1))
        except OSError:
            if attempt == retries - 1:
                raise
            time.sleep(0.5 * (attempt + 1))


def read_json(url):
    return json.loads(request_bytes(url))


def post_address(url):
    parts = urlsplit(url)
    match = POST_PATH.fullmatch(parts.path)
    if parts.scheme == "https" and parts.hostname in {"x.com", "twitter.com", "www.x.com", "www.twitter.com"} and match:
        return match.groups()
    return None


def media_path(url):
    return urlsplit(url).path.rsplit(".", 1)[0]


def full_prompt(text):
    return text.strip() if isinstance(text, str) and len(text.strip()) >= 80 else ""


def prompt_has_web_link(text):
    return bool(isinstance(text, str) and WEB_LINK.search(text))


def prompt_promotes_product(text):
    return bool(isinstance(text, str) and PRODUCT_PROMO.search(text))


def prompt_from_caption(text):
    if not isinstance(text, str):
        return ""
    marker = PROMPT_HEADER.search(text)
    if not marker:
        return ""
    extracted = re.sub(r"(?:\s+https://t\.co/\S+)+\s*$", "", text[marker.end():]).strip()
    for open_q, close_q in (('"', '"'), ("“", "”")):
        if extracted.startswith(open_q):
            end_q = extracted.rfind(close_q)
            if end_q > 80:
                extracted = extracted[1:end_q].strip()
                break
    return full_prompt(extracted)


def read_beatapi(rows):
    for row in rows:
        creator = (row.get("author") or row.get("sourceName") or "").removeprefix("@")
        url = row.get("sourceUrl") or ""
        prompt = full_prompt(row.get("prompt") or "")
        title = row.get("title")
        title_en = title.get("en", "") if isinstance(title, dict) else (title or "")
        yield Candidate(
            url, creator, title_en, row.get("category") or "",
            prompt, row.get("mode", ""), row.get("promptLanguage") or "",
        )


def read_sandbase(rows):
    for row in rows:
        prompt = prompt_from_caption(row.get("promptText") or "") if row.get("promptShared") else ""
        author = row.get("author") or {}
        handle = author.get("handle", "") if isinstance(author, dict) else ""
        yield Candidate(row["postUrl"], handle, row.get("title") or "", row.get("category") or "", prompt)


def read_apimodels(rows):
    for row in rows:
        if row.get("prompt_source") != "original":
            continue
        url = row.get("url") or ""
        if not post_address(url):
            continue
        creator = (row.get("author") or "").removeprefix("@")
        yield Candidate(
            url, creator, row.get("title_en") or "", row.get("category") or "",
            full_prompt(row.get("text") or ""), "", row.get("language") or "",
        )


def read_apiko(payload):
    rows = payload.get("cards", []) if isinstance(payload, dict) else payload
    for row in rows:
        url = row.get("sourceUrl") or ""
        author = row.get("author") or {}
        creator = (author.get("name") or "").removeprefix("@") if isinstance(author, dict) else ""
        title_en = ((row.get("text") or {}).get("en") or {}).get("title") or ""
        mode = "reference" if row.get("needsReference") else ""
        yield Candidate(
            url, creator, title_en, row.get("category") or "",
            full_prompt(row.get("prompt") or ""), mode,
        )


def read_varghq(rows):
    for row in rows:
        title = row.get("title") or ""
        for post in row.get("posts") or []:
            if not isinstance(post, list) or len(post) < 2:
                continue
            creator = str(post[0]).removeprefix("@")
            url = str(post[1])
            if post_address(url):
                yield Candidate(url, creator, title, "", "", from_post_text=True)


SOURCES = (
    (RAW + "BeatAPI/awesome-happywan-prompts/HEAD/data/cases.json", read_beatapi),
    (RAW + "sandbase-lab/awesome-happywan/HEAD/data/videos.json", read_sandbase),
    (RAW + "apimodels/happywan-prompts/HEAD/data/prompts.json", read_apimodels),
    (RAW + "tong0619453646-dev/awesome-happywan-prompts/HEAD/data/library.json", read_apiko),
    (RAW + "vargHQ/awesome-happywan-prompts/HEAD/items.json", read_varghq),
)


def discover(sources):
    candidates = []
    loaded = 0
    for url, read in sources:
        try:
            payload = read_json(url)
            if not isinstance(payload, (list, dict)):
                raise ValueError("expected a JSON list or object")
            found = list(read(payload))
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"Source skipped {url}: {error}", flush=True)
            continue
        loaded += 1
        candidates.extend(found)
        size = len(payload.get("cards", [])) if isinstance(payload, dict) else len(payload)
        print(f"Source loaded {url}: {size} rows, {len(found)} candidates", flush=True)
    return loaded, candidates


def group_posts(candidates):
    posts = defaultdict(list)
    invalid = 0
    for candidate in candidates:
        address = post_address(candidate.post_url)
        if not address or address[0].lower() != candidate.creator.lower():
            invalid += 1
            continue
        posts[address[1]].append(candidate)
    return posts, invalid


def verify_post(post_id):
    try:
        result = read_json(FX + post_id)
    except HTTPError as error:
        if error.code in {404, 410}:
            return {"status": "missing post"}
        raise
    if result.get("code") in {404, 410}:
        return {"status": "missing post"}
    tweet = result["tweet"]
    if str(tweet["id"]) != post_id:
        raise ValueError(f"FxTwitter returned a different post for {post_id}")
    videos = []
    for video in (tweet.get("media") or {}).get("videos", []):
        thumbnail = urlsplit(video.get("thumbnail_url") or "")
        url = urlsplit(video.get("url") or "")
        if (thumbnail.scheme, thumbnail.hostname, url.scheme, url.hostname) != (
            "https", "pbs.twimg.com", "https", "video.twimg.com",
        ) or video.get("type") != "video":
            continue
        videos.append({
            "thumbnail": video["thumbnail_url"], "url": video["url"],
            "duration": video.get("duration"), "width": video.get("width"), "height": video.get("height"),
        })
    return {
        "status": "found", "creator": tweet["author"]["screen_name"],
        "videos": videos, "language": tweet.get("lang") or "und",
        "prompt": prompt_from_caption(tweet["text"]),
        "likes": tweet.get("likes") or 0,
    }


def download_preview(thumbnail):
    parts = urlsplit(thumbnail)
    path = media_path(thumbnail)
    for size in ("small", "360x360", "240x240"):
        url = urlunsplit((parts.scheme, parts.netloc, path, urlencode({"format": "jpg", "name": size}), ""))
        try:
            image = request_bytes(url, MAX_PREVIEW_BYTES)
        except HTTPError as error:
            if error.code != 404:
                raise
            continue
        if len(image) < MAX_PREVIEW_BYTES and image.startswith(b"\xff\xd8") and image.endswith(b"\xff\xd9"):
            return image
    return None


def prompt_language(prompt, declared, post_language):
    if declared:
        return LANGUAGES.get(declared.lower(), declared)
    east_asian = EAST_ASIAN.findall(prompt)
    if len(east_asian) >= sum(c.isascii() and c.isalpha() for c in prompt) / 3 and east_asian:
        return "ja" if re.search(r"[\u3040-\u30ff]", prompt) else "zh-CN"
    normalized = LANGUAGES.get(post_language.lower(), post_language)
    return normalized if normalized not in {"zh-CN", "ja", "und", "qme", "zxx"} else "en"


def video_ratio(video):
    width, height = video["width"], video["height"]
    if width and height:
        nearest = min(RATIOS, key=lambda ratio: abs(width / height - ratio[0] / ratio[1]))
        if abs(width / height - nearest[0] / nearest[1]) < 0.07:
            return RATIOS[nearest]
    return None


def prompt_mode(candidates, prompt):
    declared = next((MODES[entry.mode] for entry in candidates if entry.mode in MODES), "")
    if declared == "edit" or EDIT_RE.search(prompt):
        return "edit"
    if IMAGE_START.search(prompt) and not OTHER_REFERENCE.search(prompt):
        return "i2v"
    if declared in {"i2v", "reference"}:
        return declared
    if not REFS.search(prompt):
        return "t2v"
    return "reference"


def prompt_category(candidates):
    mapped = [CATEGORY_BY_SOURCE[entry.category] for entry in candidates if entry.category in CATEGORY_BY_SOURCE]
    for preferred in ("music-videos", "ads-fashion", "dialogue-comedy", "animation"):
        if preferred in mapped:
            return preferred
    return mapped[0] if mapped else "more"


def choose_entry(post_id, candidates, verified, titles, added):
    if verified["status"] != "found":
        return verified["status"], None
    creator = verified["creator"]
    matched = [entry for entry in candidates if entry.creator.lower() == creator.lower()]
    if not matched:
        return "author mismatch", None
    videos = verified["videos"]
    if not videos:
        return "no creator video and thumbnail", None
    selected = next((entry for entry in matched if entry.prompt), None)
    verified_prompt = verified.get("prompt") or ""
    if verified_prompt and (not selected or len(verified_prompt) >= len(selected.prompt)):
        prompt = verified_prompt
    else:
        prompt = selected.prompt if selected else ""
    if not prompt:
        return "no full prompt", None
    if any(prompt_has_web_link(text) for text in (verified_prompt, *(entry.prompt for entry in matched))):
        return "prompt contains web link", None
    if prompt_promotes_product(prompt):
        return "prompt promotes another product", None
    title = titles.get(post_id) or next(
        (entry.title for entry in matched if entry.title and not EAST_ASIAN.search(entry.title)), ""
    )
    if not title:
        return "no English title", None
    if selected and selected.media_hint:
        video = next((v for v in videos if media_path(v["thumbnail"]) == media_path(selected.media_hint)), None)
        if video is None:
            return "prompt and creator video differ", None
    elif len(videos) == 1:
        video = videos[0]
    else:
        return "ambiguous creator video", None

    return "ready", {
        "id": f"x-{post_id}", "title": title, "category": prompt_category(matched),
        "mode": prompt_mode(matched, prompt),
        "duration": video["duration"], "aspect_ratio": video_ratio(video),
        "language": prompt_language(prompt, selected.language if selected else "", verified["language"]),
        "prompt": prompt, "creator": creator, "post_url": f"https://x.com/{creator}/status/{post_id}",
        "thumbnail": video["thumbnail"], "video_url": video["url"], "date_added": added,
        "likes": verified["likes"],
    }


def read_local(path, empty):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else empty


def write_if_changed(path, content):
    if path.exists() and path.read_bytes() == content:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        temp = Path(staged.name)
        try:
            staged.write(content)
            staged.close()
            temp.chmod(0o644)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def sync(root=ROOT, sources=None):
    loaded, candidates = discover(SOURCES if sources is None else sources)
    if not loaded:
        print("No source loaded. No files changed.")
        return 1

    data = root / "data"
    existing = read_local(data / "prompts.json", [])
    verification = read_local(data / "verification.json", {})
    titles = read_local(data / "english-titles.json", {})
    published = {
        address[1]
        for entry in existing
        if (address := post_address(entry["post_url"])) is not None
    }
    posts, invalid = group_posts(candidates)
    duplicates = len(candidates) - invalid - len(posts)
    results = Counter()
    if invalid:
        results["invalid X URL or creator"] = invalid
    pending = {}
    for post_id, group in sorted(posts.items()):
        if post_id in published:
            results["already published"] += 1
        elif not any(entry.prompt or entry.from_post_text for entry in group):
            results["no full prompt"] += 1
        else:
            pending[post_id] = group

    unchecked = [post_id for post_id in pending if post_id not in verification]
    added = datetime.now(timezone.utc).date().isoformat()
    new_entries = []
    new_previews = {}
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for post_id, result in zip(unchecked, pool.map(verify_post, unchecked)):
                verification[post_id] = result
            ready = {}
            for post_id, group in pending.items():
                status, entry = choose_entry(post_id, group, verification[post_id], titles, added)
                if entry:
                    ready[post_id] = entry
                else:
                    results[status] += 1
            thumbs = (entry["thumbnail"] for entry in ready.values())
            for entry, preview in zip(ready.values(), pool.map(download_preview, thumbs)):
                if preview:
                    new_entries.append(entry)
                    new_previews[entry["id"]] = preview
                else:
                    results["no thumbnail under 60 KB"] += 1
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"Verification stopped: {error}. No files changed.", flush=True)
        return 1

    entries = existing + new_entries
    for entry in entries:
        if not ID_RE.fullmatch(entry["id"]):
            raise ValueError(f"Invalid prompt id: {entry['id']}")
        write_if_changed(data / "prompts" / f"{entry['id']}.txt", entry["prompt"].encode("utf-8"))
    for entry_id, preview in new_previews.items():
        write_if_changed(root / "previews" / f"{entry_id}.jpg", preview)
    write_if_changed(data / "verification.json", json_bytes(verification))
    write_if_changed(data / "prompts.json", json_bytes(entries))

    print(f"{len(candidates)} candidates; {len(posts)} unique X posts; {duplicates} duplicates")
    print(f"FxTwitter checks: {len(unchecked)} new, {len(pending) - len(unchecked)} cached")
    print(f"X posts verified: {sum(result.get('status') == 'found' for result in verification.values())} found, "
          f"{sum(result.get('status') == 'missing post' for result in verification.values())} missing in cache")
    print(f"Published: {len(new_entries)} new, {len(entries)} total, "
          f"{len({entry['creator'].lower() for entry in entries})} creators")
    for reason, count in sorted(results.items()):
        print(f"{reason}: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(sync())
