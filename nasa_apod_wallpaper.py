#!/usr/bin/env python3
"""
NASA APOD Desktop Background Setter
Fetches the Astronomy Picture of the Day and sets it as macOS desktop background
"""

import os
import sys
import copy
import functools
import json
import plistlib
import hashlib
import random
import time
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

# Directory to store downloaded wallpapers and config
WALLPAPER_DIR = Path.home() / ".nasa_apod_wallpapers"
WALLPAPER_DIR.mkdir(exist_ok=True)

CONFIG_FILE = WALLPAPER_DIR / "config.json"
BACKFILL_STATE_FILE = WALLPAPER_DIR / "backfill_state.json"
WALLPAPER_STORE_INDEX = Path.home() / "Library/Application Support/com.apple.wallpaper/Store/Index.plist"

FETCH_ATTEMPTS = 6
FETCH_RETRY_DELAY_SECONDS = 60
DOWNLOAD_TIMEOUT_SECONDS = 30
DESKTOP_ATTEMPTS = 3
DESKTOP_RETRY_DELAY_SECONDS = 5
CACHE_IMAGE_COUNT = 60
MAX_FILL_UPSCALE = 2.0
IMAGE_EXTENSIONS = {
    '.jpg', '.jpeg', '.png', '.gif', '.webp', '.heic', '.tif', '.tiff'
}


def load_config():
    """Load configuration dictionary from config file."""
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, 'r') as f:
                return json.load(f)
        except Exception as e:
            print(f"Warning: Could not read config file: {e}")
    return {}


def load_api_key(config=None):
    """Load API key from config file or environment variable"""
    # First try environment variable
    api_key = os.environ.get("NASA_API_KEY")
    if api_key:
        return api_key

    # Then try config dict
    if config and config.get('api_key'):
        return config.get('api_key')

    # Then try config file
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, 'r') as f:
                cfg = json.load(f)
                api_key = cfg.get('api_key')
                if api_key:
                    return api_key
        except Exception as e:
            print(f"Warning: Could not read config file: {e}")

    # Prompt user to set up API key
    print("\n" + "=" * 60)
    print("NASA API Key Required")
    print("=" * 60)
    print("\nTo use this script, you need a free NASA API key.")
    print("\n1. Get your key at: https://api.nasa.gov/")
    print("2. Run this script again and enter your key when prompted")
    print("\nOr set it as an environment variable:")
    print("   export NASA_API_KEY='your_key_here'")
    print("\nOr create a config file at:")
    print(f"   {CONFIG_FILE}")
    print('   With content: {"api_key": "your_key_here"}')
    print("=" * 60)

    # Try to get key interactively
    try:
        api_key = input("\nEnter your NASA API key (press Enter to use DEMO_KEY, or Ctrl+C to exit): ").strip()
        if not api_key:
            api_key = "DEMO_KEY"
        current_cfg = load_config()
        current_cfg["api_key"] = api_key
        # Save it to config file
        with open(CONFIG_FILE, 'w') as f:
            json.dump(current_cfg, f, indent=2)
        print(f"\nAPI key saved to {CONFIG_FILE}")
        return api_key
    except (KeyboardInterrupt, EOFError):
        print("\nSetup cancelled.")

    sys.exit(1)


# Load API key
CONFIG = load_config()
NASA_API_KEY = load_api_key(CONFIG)
APOD_API_URL = f"https://api.nasa.gov/planetary/apod?api_key={NASA_API_KEY}"
SCIENCE_NASA_SITE_URL = "https://science.nasa.gov/apod"
APOD_SITE_URL = SCIENCE_NASA_SITE_URL
SCIENCE_NASA_ASSETS_URL = "https://assets.science.nasa.gov/content/dam/science/cds/apod/apod"
SCIENCE_NASA_FEED_URL = "https://science.nasa.gov/feed/apod-basic/"
SCIENCE_NASA_API_URL = "https://science.nasa.gov/wp-json/wp/v2/image-article"


def fetch_apod_data(date=None, exit_on_error=True, max_attempts=FETCH_ATTEMPTS):
    """Fetch the APOD metadata from NASA API. Returns data dict, or None on failure if exit_on_error=False."""
    url = APOD_API_URL
    if date:
        url += f"&date={date}"

    for attempt in range(1, max_attempts + 1):
        try:
            print(f"Fetching NASA APOD data{f' for {date}' if date else ''}...", flush=True)
            with urllib.request.urlopen(url, timeout=10) as response:
                data = json.loads(response.read().decode())
            if not is_site_placeholder_image(data.get('hdurl') or data.get('url')):
                return data
            print("The NASA API returned the science.nasa.gov logo instead of the APOD image.", flush=True)
            retry = False
        except urllib.error.HTTPError as e:
            print(f"HTTP Error {e.code}: {e.reason}", flush=True)
            if e.code == 429:
                print("Rate limit reached on NASA API. Skipping retries to use cache fallback.", flush=True)
                retry = False
            else:
                retry = e.code in {500, 502, 503, 504}
        except urllib.error.URLError as e:
            print(f"Error fetching APOD data: {e}", flush=True)
            retry = True
        except Exception as e:
            print(f"Unexpected error: {e}", flush=True)
            retry = True

        if retry and attempt < max_attempts:
            print(f"Retrying in {FETCH_RETRY_DELAY_SECONDS} seconds...", flush=True)
            time.sleep(FETCH_RETRY_DELAY_SECONDS)
            continue

        if exit_on_error:
            sys.exit(1)
        return None


def is_site_placeholder_image(url):
    """Check if a URL is a science.nasa.gov theme asset, such as the NASA logo."""
    return '/wp-content/themes/' in urllib.parse.urlparse(url or '').path


def fetch_apod_from_feed(target_date=None):
    """Fetch APOD metadata from NASA Science RSS feed. Returns data dict, or None on failure."""
    if target_date is None:
        target_date = datetime.now().strftime('%Y-%m-%d')
    print(f"Fetching NASA APOD from NASA Science feed for {target_date}...", flush=True)
    req = urllib.request.Request(SCIENCE_NASA_FEED_URL, headers={'User-Agent': 'Mozilla/5.0'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            tree = ET.parse(resp)
        ns = {'apod': 'https://science.nasa.gov/apod/'}
        channel = tree.getroot().find('channel')
        if channel is None:
            return None
        for item in channel.findall('item'):
            pub_date_elem = item.find('pubDate')
            if pub_date_elem is None or not pub_date_elem.text:
                continue
            try:
                pub_dt = datetime.strptime(pub_date_elem.text[:16].strip(), '%a, %d %b %Y')
                item_date = pub_dt.strftime('%Y-%m-%d')
            except ValueError:
                continue
            if item_date == target_date:
                title_elem = item.find('title')
                title = title_elem.text if title_elem is not None else 'NASA APOD'
                link_elem = item.find('link')
                page_url = link_elem.text if link_elem is not None else ''
                hdurl_elem = item.find('apod:hdurl', ns)
                raw_hdurl = hdurl_elem.text.replace('&amp;', '&') if hdurl_elem is not None and hdurl_elem.text else None
                url_elem = item.find('apod:url', ns)
                raw_url = url_elem.text if url_elem is not None and url_elem.text else page_url

                hdurl = master_image_url(raw_hdurl) if raw_hdurl else None

                explanation_elem = item.find('apod:explanation', ns)
                explanation = ''
                if explanation_elem is not None and explanation_elem.text:
                    explanation = re.sub(r'<[^>]+>', '', explanation_elem.text).strip()
                    if explanation.lower().startswith('explanation:'):
                        explanation = explanation[12:].strip()

                return {
                    'title': title,
                    'date': item_date,
                    'explanation': explanation,
                    'hdurl': hdurl or raw_url,
                    'url': raw_url or hdurl,
                    'media_type': 'image' if (hdurl or raw_url) else 'other',
                }
    except Exception as e:
        print(f"Error fetching APOD from NASA Science feed: {e}", flush=True)
    return None


def fetch_apod_article_by_url(url):
    """Fetch APOD metadata directly from a science.nasa.gov image-article URL."""
    try:
        print(f"Fetching APOD article from {url}...", flush=True)
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=15) as resp:
            html = resp.read().decode('utf-8', errors='ignore')

        title_match = re.search(r'<h1[^>]*>(.*?)</h1>', html, re.DOTALL)
        title = re.sub(r'<[^>]+>', '', title_match.group(1)).strip() if title_match else 'NASA APOD'
        if title.startswith('APOD:'):
            title = re.sub(r'^APOD:\s*\d{4}\s+[A-Za-z]+\s+\d{1,2}\s*[\u2013-]\s*', '', title)

        date_match = re.search(r'apod-(\d{4})-([a-z]+)-(\d{1,2})', url)
        if date_match:
            year, month_name, day = date_match.groups()
            dt = datetime.strptime(f'{year}-{month_name}-{day}', '%Y-%B-%d')
            date_str = dt.strftime('%Y-%m-%d')
        else:
            date_str = datetime.now().strftime('%Y-%m-%d')

        img_match = re.search(r'href=[\"\'](https://assets\.science\.nasa\.gov/[^\"\']*(?:\.jpg|\.jpeg|\.png)[^\"\']*)[\"\']', html)
        if not img_match:
            img_match = re.search(r'content=[\"\'](https://assets\.science\.nasa\.gov/[^\"\']*(?:\.jpg|\.jpeg|\.png)[^\"\']*)[\"\']', html)
        if not img_match:
            img_match = re.search(r'src=[\"\'](https://assets\.science\.nasa\.gov/[^\"\']*(?:\.jpg|\.jpeg|\.png)[^\"\']*)[\"\']', html)
        raw_img = img_match.group(1).replace('&amp;', '&') if img_match else None

        full_res = master_image_url(raw_img) if raw_img else None

        exp_match = re.search(r'media-detail-hero__description\">(.*?)</p>', html, re.DOTALL)
        if exp_match:
            explanation = re.sub(r'<[^>]+>', '', exp_match.group(1)).strip()
            if explanation.lower().startswith('explanation:'):
                explanation = explanation[12:].strip()
        else:
            explanation = ''

        return {
            'title': title,
            'date': date_str,
            'explanation': explanation,
            'hdurl': full_res,
            'url': url,
            'media_type': 'image' if full_res else 'other',
        }
    except Exception as e:
        print(f"Error fetching APOD article: {e}", flush=True)
    return None


def master_image_url(url):
    """Return the full-size assets.science.nasa.gov master URL for a CDN image URL."""
    parsed = urllib.parse.urlparse(url)
    if 'assets.science.nasa.gov' not in parsed.netloc:
        return url
    path = re.sub(r'/jcr:content/renditions/.*', '', parsed.path)
    path = path.replace('/dynamicimage/assets/', '/content/dam/')
    return f"https://assets.science.nasa.gov{path}"


def fetch_apod_from_science_api(target_date):
    """Fetch APOD metadata for a date from the science.nasa.gov WordPress REST API."""
    try:
        print(f"Searching science.nasa.gov API for {target_date}...", flush=True)
        day_before = (datetime.strptime(target_date, '%Y-%m-%d') - timedelta(days=1)).strftime('%Y-%m-%d')
        api_url = (
            f"{SCIENCE_NASA_API_URL}?"
            f"categories=22766&after={day_before}T23:59:59&before={target_date}T23:59:59"
        )
        req = urllib.request.Request(api_url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=15) as resp:
            posts = json.load(resp)
        if not posts or not isinstance(posts, list):
            return None
        item = posts[0]
        title = item.get('title', {}).get('rendered', 'NASA APOD')
        title = title.replace('&#8211;', '-').replace('&#8217;', "'").replace('&amp;', '&')
        if title.startswith('APOD:'):
            title = re.sub(r'^APOD:\s*\d{4}\s+[A-Za-z]+\s+\d{1,2}\s*[\u2013-]\s*', '', title)
        article_link = item.get('link', '')
        img_url = (item.get('featured_image') or {}).get('file') or item.get('featured_image_url')
        full_res = master_image_url(img_url) if img_url else None

        explanation = ''
        content_html = item.get('content', {}).get('rendered', '')
        exp_match = re.search(r'media-detail-hero__description\">(.*?)</p>', content_html, re.DOTALL)
        if exp_match:
            explanation = re.sub(r'<[^>]+>', '', exp_match.group(1)).strip()
            if explanation.lower().startswith('explanation:'):
                explanation = explanation[12:].strip()

        if re.search(r'<iframe\b', content_html, re.IGNORECASE):
            media_type = 'embed'
        elif re.search(r'<video\b', content_html, re.IGNORECASE):
            media_type = 'video'
        else:
            media_type = 'image' if full_res else 'other'

        return {
            'title': title,
            'date': target_date,
            'explanation': explanation,
            'hdurl': full_res,
            'url': article_link or full_res,
            'media_type': media_type,
        }
    except Exception as e:
        print(f"Error querying science.nasa.gov API: {e}", flush=True)
    return None


def fetch_apod_from_science_nasa(target_date=None):
    """Fetch APOD metadata from science.nasa.gov, with the image path from the WP REST API."""
    if target_date and str(target_date).startswith(('http://', 'https://')):
        return fetch_apod_article_by_url(target_date)

    if target_date is None:
        target_date = datetime.now().strftime('%Y-%m-%d')

    data = fetch_apod_from_feed(target_date)
    api_data = fetch_apod_from_science_api(target_date)
    if data is None:
        return api_data
    if api_data and api_data.get('hdurl'):
        data['hdurl'] = api_data['hdurl']
        data['media_type'] = api_data['media_type']
    return data


def fetch_apod_with_fallback(date=None, exit_on_error=True):
    """Fetch APOD data primarily from science.nasa.gov, with fallback to yesterday if needed."""
    if date and str(date).startswith(('http://', 'https://')):
        data = fetch_apod_from_science_nasa(date)
        if data is not None:
            return data
        if exit_on_error:
            sys.exit(1)
        return None

    if date:
        data = fetch_apod_from_science_nasa(date)
        if data is not None:
            return data
        data = fetch_apod_data(date, exit_on_error=False, max_attempts=1)
        if data is not None:
            return data
        if exit_on_error:
            sys.exit(1)
        return None

    today = datetime.now().strftime('%Y-%m-%d')
    data = fetch_apod_from_science_nasa(today)
    if data is not None:
        return data

    data = fetch_apod_data(today, exit_on_error=False, max_attempts=1)
    if data is not None:
        return data

    yesterday = (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d')
    print(f"Could not fetch today's APOD, fetching yesterday ({yesterday})...")
    data = fetch_apod_from_science_nasa(yesterday)
    if data is not None:
        return data

    data = fetch_apod_data(yesterday, exit_on_error=False, max_attempts=1)
    if data is not None:
        return data

    if exit_on_error:
        sys.exit(1)
    return None


def download_image(url, filename, exit_on_error=True):
    """Download the image from the given URL. Returns path, or None on failure."""
    filepath = WALLPAPER_DIR / filename
    temporary_path = filepath.with_suffix(f"{filepath.suffix}.download")

    try:
        print(f"Downloading image from: {url}")
        with urllib.request.urlopen(ascii_url(url), timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            temporary_path.write_bytes(response.read())
        if not is_valid_image(temporary_path):
            raise ValueError("The download is not a valid image")
        duplicate = find_duplicate_image(temporary_path, filepath)
        if duplicate is not None:
            raise ValueError(f"The download matches another cached image: {duplicate.name}")
        temporary_path.replace(filepath)

        print(f"Image saved to: {filepath}")
        return filepath
    except Exception as e:
        if temporary_path.exists():
            temporary_path.unlink()
        print(f"Error downloading image: {e}")
        if exit_on_error:
            sys.exit(1)
        return None


def ascii_url(url):
    """Percent-encode the non-ASCII characters in a URL."""
    return urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%")


def file_sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def find_duplicate_image(path, target_path):
    """Return a cached APOD image for another date with the same content, or None."""
    digest = file_sha256(path)
    for cached in WALLPAPER_DIR.glob("apod_*"):
        if (
            cached.is_file()
            and cached.stem != target_path.stem
            and cached.suffix.lower() in IMAGE_EXTENSIONS
            and file_sha256(cached) == digest
        ):
            return cached
    return None


def image_extension(url):
    """Return a supported image extension from a URL."""
    extension = Path(urllib.parse.urlparse(url).path).suffix.lower()
    return extension if extension in IMAGE_EXTENSIONS else '.jpg'


def fetch_apod_page_image_url(date_str):
    """Fetch the full-size image URL for a date from science.nasa.gov."""
    data = fetch_apod_from_science_nasa(date_str)
    if data and data.get('hdurl'):
        return data['hdurl']
    return None


def to_science_nasa_urls(url, date_str):
    """Convert an image URL to its assets.science.nasa.gov master URL."""
    try:
        parsed = urllib.parse.urlparse(url)
        if 'assets.science.nasa.gov' in parsed.netloc:
            return [master_image_url(url)]
        if 'apod.nasa.gov' in parsed.netloc or not parsed.netloc:
            filename = Path(parsed.path).name
            if filename:
                date = datetime.strptime(date_str, '%Y-%m-%d')
                month = date.strftime('%B').lower()
                return [f"{SCIENCE_NASA_ASSETS_URL}/{date.year}/{month}/{filename}"]
    except Exception:
        pass
    return []


def image_download_urls(url, date_str):
    """Return the URLs to try for an image, never the retired apod.nasa.gov host."""
    urls = to_science_nasa_urls(url, date_str)
    parsed = urllib.parse.urlparse(url)
    if parsed.netloc and 'apod.nasa.gov' not in parsed.netloc and url not in urls:
        urls.append(url)
    return urls


def download_apod_image(apod_data, date_str, exit_on_error=True):
    """Download the full-size APOD image, falling back to the science.nasa.gov API image."""
    if date_str in load_config().get('rejected_dates', []):
        print(f"The APOD for {date_str} is in rejected_dates. Skip the download.")
        return None
    tried = set()

    def download_from(source_url):
        filename = f"apod_{date_str}{image_extension(source_url)}"
        for url in image_download_urls(source_url, date_str):
            if url in tried:
                continue
            tried.add(url)
            image_path = download_image(url, filename, exit_on_error=False)
            if image_path is not None:
                return image_path
        return None

    api_url = apod_data.get('hdurl')
    image_path = download_from(api_url) if api_url else None
    if image_path is None:
        page_url = fetch_apod_page_image_url(date_str)
        image_path = download_from(page_url) if page_url else None
    if image_path is not None:
        return image_path

    print("Error: Could not download a full-resolution APOD image")
    if exit_on_error:
        sys.exit(1)
    return None


def image_dimensions(path):
    """Return the (width, height) of an image in pixels, or None if it is not a valid image."""
    try:
        result = subprocess.run(
            ['/usr/bin/sips', '-g', 'pixelWidth', '-g', 'pixelHeight', str(path)],
            check=True, capture_output=True, text=True, timeout=10,
        )
        dimensions = [
            line.split(':', 1)[1].strip()
            for line in result.stdout.splitlines()
            if line.strip().startswith(('pixelWidth:', 'pixelHeight:'))
        ]
        if len(dimensions) == 2 and all(value.isdecimal() and int(value) > 0 for value in dimensions):
            return tuple(int(value) for value in dimensions)
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def is_valid_image(path):
    return image_dimensions(path) is not None


@functools.lru_cache(maxsize=None)
def primary_display_size():
    """Return the (width, height) of the main display in pixels, or None if it is unknown."""
    script = '''
    ObjC.import('CoreGraphics');
    var mode = $.CGDisplayCopyDisplayMode($.CGMainDisplayID());
    JSON.stringify([Number($.CGDisplayModeGetPixelWidth(mode)), Number($.CGDisplayModeGetPixelHeight(mode))]);
    '''
    try:
        result = subprocess.run(
            ['/usr/bin/osascript', '-l', 'JavaScript', '-e', script],
            check=True, capture_output=True, text=True, timeout=10,
        )
        width, height = json.loads(result.stdout)
        if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
            return width, height
    except Exception as error:
        print(f"Cannot read the display size: {error}")
    return None


def is_low_resolution(size):
    """Check if Fill on the main display would upscale an image more than MAX_FILL_UPSCALE times."""
    display = primary_display_size()
    if not display or not size:
        return False
    return max(display_side / image_side for display_side, image_side in zip(display, size)) > MAX_FILL_UPSCALE


def cached_image_files():
    """Return cached APOD images that are large enough for the main display."""
    images = []
    for path in WALLPAPER_DIR.glob("apod_*"):
        if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS:
            size = image_dimensions(path)
            if size is not None and not is_low_resolution(size):
                images.append(path)
    return images


def pick_cache_images(exclude_path, count):
    """Pick distinct cached APOD images, excluding the given path."""
    today = datetime.now().strftime('%Y-%m-%d')
    candidates = [path for path in cached_image_files() if path.stem != f'apod_{today}']
    if exclude_path is not None:
        candidates = [
            path for path in candidates
            if path.resolve() != Path(exclude_path).resolve()
        ]
    random.shuffle(candidates)
    return candidates[:count]


def pick_random_cached_wallpaper(exclude_paths=None, exclude_date=None):
    """Pick a random cached APOD image, preferring older ones not currently displayed."""
    candidates = cached_image_files()
    if not candidates:
        return None

    if exclude_date is None:
        exclude_date = datetime.now().strftime('%Y-%m-%d')

    try:
        target_dt = datetime.strptime(exclude_date, '%Y-%m-%d')

        def is_older(p):
            try:
                p_date_str = p.stem.replace("apod_", "")
                return datetime.strptime(p_date_str, '%Y-%m-%d') < target_dt
            except ValueError:
                return not p.stem.startswith(f"apod_{exclude_date}")

        older_candidates = [p for p in candidates if is_older(p)]
    except ValueError:
        date_prefix = f"apod_{exclude_date}"
        older_candidates = [p for p in candidates if not p.stem.startswith(date_prefix)]

    if older_candidates:
        candidates = older_candidates

    if exclude_paths:
        if isinstance(exclude_paths, (str, Path)):
            exclude_paths = [exclude_paths]
        exclude_resolved = {Path(p).resolve() for p in exclude_paths if p is not None}
        filtered = [p for p in candidates if p.resolve() not in exclude_resolved]
        if filtered:
            candidates = filtered

    return random.choice(candidates)


def get_desktop_contexts():
    script = '''
    ObjC.import('Foundation');
    ObjC.import('ColorSync');
    var displayUUIDs = Application('System Events').desktops().map(function (display) {
        var uuid = $.CGDisplayCreateUUIDFromDisplayID(display.id());
        return ObjC.unwrap(ObjC.castRefToObject($.CFUUIDCreateString(null, uuid)));
    });
    var prefs = ObjC.deepUnwrap(
        $.NSUserDefaults.standardUserDefaults.persistentDomainForName('com.apple.spaces')
    );
    JSON.stringify({
        display_uuids: displayUUIDs,
        monitors: prefs.SpacesDisplayConfiguration['Management Data'].Monitors
    });
    '''
    try:
        result = subprocess.run(
            ['/usr/bin/osascript', '-l', 'JavaScript', '-e', script],
            check=True, capture_output=True, text=True, timeout=10,
        )
        data = json.loads(result.stdout)
        contexts = []
        for display_uuid in data['display_uuids']:
            monitor = None
            for identifier in (display_uuid, 'Main'):
                monitor = next((
                    item for item in data['monitors']
                    if item.get('Display Identifier') == identifier and item.get('Spaces')
                ), None)
                if monitor is not None:
                    break
            if monitor is None:
                raise ValueError('A display has no Space information')
            normal_spaces = [space for space in monitor['Spaces'] if space.get('type', 0) == 0]
            if not normal_spaces:
                raise ValueError('A display has no normal desktops')
            for space in normal_spaces:
                context = {
                    'display_uuid': display_uuid,
                    'space_uuid': space['uuid'],
                    'current_space_uuid': monitor['Current Space']['uuid'],
                }
                if not display_uuid or not all(isinstance(value, str) for value in context.values()):
                    raise ValueError('The desktop identifiers are invalid')
                contexts.append(context)
        return contexts
    except Exception as error:
        print(f"Cannot identify the desktops: {error}")
    return []


DEFAULT_WALLPAPER_CONFIGURATION = {
    'backgroundColor': {
        'components': [0.2549019607843137, 0.4117647058823529, 0.6666666666666666, 1.0],
        'colorSpace': b'bplist00_\x10\x17kCGColorSpaceGenericRGB\x08\x00\x00\x00\x00\x00\x00\x01\x01\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"'
    },
    'placement': 1,
}


def choice_matches_image(choice, url):
    """Check if an existing wallpaper store Choice matches the specified image URL."""
    if not isinstance(choice, dict):
        return False
    if choice.get('Provider') != 'com.apple.wallpaper.choice.image':
        return False
    cfg_raw = choice.get('Configuration')
    if cfg_raw:
        try:
            cfg = plistlib.loads(cfg_raw)
            if isinstance(cfg, dict) and cfg.get('type') == 'imageFile':
                if cfg.get('url', {}).get('relative') == url:
                    return True
        except Exception:
            pass
    files = choice.get('Files', [])
    if files and isinstance(files, list) and isinstance(files[0], dict):
        if files[0].get('relative') == url:
            return True
    return False


def set_wallpapers_in_store(assignments):
    if not assignments or not WALLPAPER_STORE_INDEX.exists():
        return False
    temporary_path = None
    try:
        with open(WALLPAPER_STORE_INDEX, "rb") as f:
            data = plistlib.load(f)
        has_changes = False
        for context, image_path in assignments:
            space = data['Spaces'][context['space_uuid']]
            display = copy.deepcopy(space.get('Displays', {}).get(context['display_uuid'], {}))
            desktop = display.get('Desktop') or copy.deepcopy(space.get('Default', {}).get('Desktop'))
            if not desktop or not desktop.get('Content', {}).get('Choices'):
                return False
            url = Path(image_path).resolve().as_uri()
            existing_choices = desktop.get('Content', {}).get('Choices', [])
            if not existing_choices or not choice_matches_image(existing_choices[0], url):
                has_changes = True
            cfg_dict = copy.deepcopy(DEFAULT_WALLPAPER_CONFIGURATION)
            if existing_choices and existing_choices[0].get('Configuration'):
                try:
                    loaded = plistlib.loads(existing_choices[0]['Configuration'])
                    if isinstance(loaded, dict):
                        cfg_dict.update(loaded)
                except Exception:
                    pass
            cfg_dict['type'] = 'imageFile'
            cfg_dict['url'] = {'relative': url}
            desktop['Content']['Choices'] = [{
                'Provider': 'com.apple.wallpaper.choice.image',
                'Files': [{'relative': url}],
                'Configuration': plistlib.dumps(cfg_dict, fmt=plistlib.FMT_BINARY),
            }]
            display['Desktop'] = desktop
            space.setdefault('Displays', {})[context['display_uuid']] = display
            if 'Displays' in data and context['display_uuid'] in data['Displays']:
                data['Displays'][context['display_uuid']]['Desktop'] = copy.deepcopy(desktop)
        if not has_changes:
            return True
        contents = plistlib.dumps(data, fmt=plistlib.FMT_BINARY)
        with tempfile.NamedTemporaryFile(dir=WALLPAPER_STORE_INDEX.parent, delete=False) as f:
            temporary_path = Path(f.name)
            os.fchmod(f.fileno(), WALLPAPER_STORE_INDEX.stat().st_mode & 0o777)
            f.write(contents)
        temporary_path.replace(WALLPAPER_STORE_INDEX)
        subprocess.run(['/usr/bin/killall', 'WallpaperAgent'], check=False, timeout=10)
        return True
    except Exception as error:
        print(f"Cannot update the wallpaper store: {error}")
        return False
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def load_wallpaper_state():
    try:
        state = json.loads((WALLPAPER_DIR / 'wallpaper_state.json').read_text())
        if (not isinstance(state, dict)
                or not isinstance(state.get('date'), (str, type(None)))
                or not isinstance(state.get('primary'), (str, type(None)))
                or not isinstance(state.get('desktops', {}), dict)):
            raise ValueError('Invalid wallpaper state')
        for entry in state.get('desktops', {}).values():
            if (not isinstance(entry, dict)
                    or not isinstance(entry.get('path'), str)
                    or not isinstance(entry.get('date'), (str, type(None)))):
                raise ValueError('Invalid desktop assignment')
        return state
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        print(f"Cannot read the saved wallpaper choices: {error}")
        return {}


def save_wallpaper_state(state):
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=WALLPAPER_DIR, delete=False) as output:
            temporary_path = Path(output.name)
            json.dump(state, output, indent=2)
            output.write('\n')
        temporary_path.replace(WALLPAPER_DIR / 'wallpaper_state.json')
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def set_macos_wallpaper(image_path, desktop_1_only=False, apod_date=None, shuffle=False):
    """Set the macOS desktop wallpaper (desktop 1 only, or all desktops)."""
    state = load_wallpaper_state()
    if apod_date is None:
        apod_date = state.get('date')
    desktops = state.setdefault('desktops', {})
    for attempt in range(1, DESKTOP_ATTEMPTS + 1):
        try:
            contexts = get_desktop_contexts()
            if not contexts:
                raise RuntimeError("No macOS desktops are available")
            assignments = [(contexts[0], image_path)]
            if not desktop_1_only and len(contexts) > 1:
                cached_images = pick_cache_images(image_path, None)
                if cached_images:
                    candidates = {str(path.resolve()): path for path in cached_images}
                    used = {entry['path'] for entry in desktops.values()
                            if not shuffle and entry.get('date') == apod_date
                            and entry['path'] in candidates}
                    for context in contexts[1:]:
                        key = context['display_uuid'] + '/' + context['space_uuid']
                        previous = desktops.get(key, {})
                        path = previous.get('path')
                        if shuffle or previous.get('date') != apod_date or path not in candidates:
                            available = [item for item in candidates if item not in used and item != path]
                            available = available or [item for item in candidates if item != path] or list(candidates)
                            path = available[0]
                        desktops[key] = {'date': apod_date, 'path': path}
                        used.add(path)
                        assignments.append((context, candidates[path]))
                else:
                    print("No other cached image is available. Other desktops keep their wallpaper.")
            shuffle = False
            if not set_wallpapers_in_store(assignments):
                raise RuntimeError("The wallpaper store update failed")
            state.update(date=apod_date, primary=str(Path(image_path).resolve()))
            save_wallpaper_state(state)
            for index, (_, path) in enumerate(assignments, start=1):
                print(f"Desktop {index}: {Path(path).name}")
            return
        except (OSError, subprocess.CalledProcessError, RuntimeError, ValueError) as e:
            if attempt < DESKTOP_ATTEMPTS:
                print(f"Could not set the wallpaper: {e}")
                print(f"Retrying in {DESKTOP_RETRY_DELAY_SECONDS} seconds...")
                time.sleep(DESKTOP_RETRY_DELAY_SECONDS)
                continue
            print(f"Error setting wallpaper: {e}")
            sys.exit(1)


def send_notification(title, description):
    """Send a macOS notification with the APOD details"""
    try:
        # Truncate description to first 200 chars or first sentence
        desc_short = description[:200]
        if len(description) > 200:
            # Try to end at a sentence
            last_period = desc_short.rfind('. ')
            if last_period > 100:  # Only truncate at sentence if it's reasonable length
                desc_short = desc_short[:last_period + 1]
            else:
                desc_short += "..."

        # Try terminal-notifier first (if installed via Homebrew)
        try:
            subprocess.run([
                'terminal-notifier',
                '-title', 'NASA APOD',
                '-subtitle', title,
                '-message', desc_short,
                '-sound', 'default'
            ], check=True, capture_output=True)
            return
        except FileNotFoundError:
            # Fall back to AppleScript if terminal-notifier not installed
            pass

        # Fallback: AppleScript notification
        title_escaped = title.replace('\\', '\\\\').replace('"', '\\"')
        desc_escaped = desc_short.replace('\\', '\\\\').replace('"', '\\"')
        script = f'''
        display notification "{desc_escaped}" with title "NASA APOD" subtitle "{title_escaped}"
        '''
        subprocess.run(['osascript', '-e', script], check=True)
    except Exception as e:
        # Don't fail if notification fails
        print(f"Note: Could not send notification: {e}")


def cleanup_old_images(keep_count=None):
    """Remove old APOD images, keeping only the most recent ones"""
    if keep_count is None:
        keep_count = load_config().get("keep_count", CACHE_IMAGE_COUNT)
    try:
        image_files = [
            path for path in WALLPAPER_DIR.glob("apod_*")
            if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS
        ]

        if len(image_files) <= keep_count:
            return  # Nothing to clean up

        # Sort by APOD date (newest first)
        image_files.sort(key=lambda f: f.stem, reverse=True)

        # Delete older files beyond keep_count
        files_to_delete = image_files[keep_count:]
        deleted_count = 0

        for old_file in files_to_delete:
            try:
                old_file.unlink()
                deleted_count += 1
            except Exception as e:
                print(f"Warning: Could not delete {old_file.name}: {e}")

        if deleted_count > 0:
            print(f"\nCleaned up {deleted_count} old wallpaper(s)")
    except Exception as e:
        print(f"Warning: Error during cleanup: {e}")


def backfill(days):
    """Download the last N days of APODs without setting wallpaper or notifying."""
    print("=" * 60, flush=True)
    print(f"NASA APOD Backfill - last {days} days", flush=True)
    print("=" * 60, flush=True)

    downloaded = 0
    skipped_existing = 0
    skipped_video = 0
    failed = 0
    cached_dates = {path.stem for path in cached_image_files()}

    for offset in range(days):
        date_str = (datetime.now() - timedelta(days=offset)).strftime('%Y-%m-%d')

        # Skip dates we already have cached (any extension)
        if f"apod_{date_str}" in cached_dates:
            print(f"  {date_str}: already cached", flush=True)
            skipped_existing += 1
            continue

        data = fetch_apod_from_science_nasa(date_str)
        if data is None:
            data = fetch_apod_data(date_str, exit_on_error=False, max_attempts=1)
        if data is None:
            print(f"  {date_str}: unavailable", flush=True)
            failed += 1
            continue
        if data.get('media_type') == 'embed' or (data.get('media_type') != 'image' and not data.get('hdurl')):
            print(f"  {date_str}: skipping ({data.get('media_type')})", flush=True)
            skipped_video += 1
            continue

        if download_apod_image(data, date_str, exit_on_error=False) is not None:
            downloaded += 1
        else:
            failed += 1

    print("\n" + "=" * 60, flush=True)
    print(f"Backfill complete: {downloaded} downloaded, "
          f"{skipped_existing} already cached, "
          f"{skipped_video} non-image, "
          f"{failed} failed", flush=True)
    print("=" * 60, flush=True)

    cleanup_old_images(keep_count=max(CACHE_IMAGE_COUNT, days))


def load_backfill_state():
    """Load auto-backfill tracking state."""
    if BACKFILL_STATE_FILE.exists():
        try:
            with open(BACKFILL_STATE_FILE, "r") as f:
                state = json.load(f)
                if isinstance(state, dict):
                    return state
        except Exception as e:
            print(f"Warning: Could not read backfill state: {e}")
    return {}


def save_backfill_state(state):
    """Save auto-backfill tracking state atomically."""
    try:
        temporary_path = BACKFILL_STATE_FILE.with_suffix(f"{BACKFILL_STATE_FILE.suffix}.tmp")
        with open(temporary_path, "w") as f:
            json.dump(state, f, indent=2)
        temporary_path.replace(BACKFILL_STATE_FILE)
    except Exception as e:
        print(f"Warning: Could not save backfill state: {e}")


def get_auto_backfill_days(config):
    """Determine the number of days to auto-backfill from CLI args or config."""
    if "--no-auto-backfill" in sys.argv:
        return 0
    for arg in sys.argv:
        if arg.startswith("--auto-backfill="):
            try:
                return int(arg.split("=", 1)[1])
            except ValueError:
                return 7
        if arg == "--auto-backfill":
            return 7
    days = config.get("auto_backfill_days")
    if days is not None:
        try:
            return int(days)
        except (ValueError, TypeError):
            return 7
    if config.get("auto_backfill"):
        return 7
    return 0


def auto_backfill(days=7):
    """Automatically check and backfill missing APOD images within the last `days` days."""
    if days <= 0:
        return

    state = load_backfill_state()
    checked = state.get("checked_dates", {})
    now = datetime.now()

    # Fast-check missing days (excluding today, which main handles)
    missing_dates = []
    for offset in range(1, days + 1):
        date_str = (now - timedelta(days=offset)).strftime('%Y-%m-%d')
        # Check if any image file already exists on disk for this date
        if any(WALLPAPER_DIR.glob(f"apod_{date_str}.*")):
            continue
        # Check if already checked and marked non-image/video/unavailable
        if date_str in checked:
            continue
        missing_dates.append(date_str)

    if not missing_dates:
        return

    downloaded = 0
    updated_checked = dict(checked)

    for date_str in missing_dates:
        data = fetch_apod_from_science_nasa(date_str)
        if data is None:
            data = fetch_apod_data(date_str, exit_on_error=False, max_attempts=1)
        if data is None:
            updated_checked[date_str] = "unavailable"
            continue
        if data.get('media_type') == 'embed' or (data.get('media_type') != 'image' and not data.get('hdurl')):
            updated_checked[date_str] = "video"
            continue

        if download_apod_image(data, date_str, exit_on_error=False) is not None:
            downloaded += 1
            updated_checked[date_str] = "downloaded"
        else:
            updated_checked[date_str] = "failed"

    # Retain checked records for the last 60 days to keep file small
    cutoff = (now - timedelta(days=max(60, days * 2))).strftime('%Y-%m-%d')
    pruned_checked = {k: v for k, v in updated_checked.items() if k >= cutoff}

    state["last_run"] = now.isoformat()
    state["checked_dates"] = pruned_checked
    save_backfill_state(state)

    if downloaded > 0:
        print(f"Auto-backfill: cached {downloaded} missing APOD image(s).", flush=True)
        cleanup_old_images()


def get_current_desktop_1_wallpaper():
    """Return the Path to the current wallpaper set on desktop 1, or None."""
    contexts = get_desktop_contexts()
    if not contexts:
        return None
    context = contexts[0]
    if WALLPAPER_STORE_INDEX.exists():
        try:
            with open(WALLPAPER_STORE_INDEX, "rb") as f:
                data = plistlib.load(f)
            space = data['Spaces'][context['space_uuid']]
            desktop = space.get('Displays', {}).get(context['display_uuid'], {}).get('Desktop')
            desktop = desktop or space.get('Default', {}).get('Desktop', {})
            choices = desktop.get('Content', {}).get('Choices', [])
            if choices:
                configuration = plistlib.loads(choices[0]['Configuration'])
                if configuration.get('type') != 'imageFile':
                    return None
                url = urllib.parse.urlparse(configuration['url']['relative'])
                if url.scheme == 'file':
                    return Path(urllib.parse.unquote(url.path))
        except Exception:
            pass

    if context['space_uuid'] != context['current_space_uuid']:
        return None
    try:
        result = subprocess.run(
            ['osascript', '-e', 'tell application "System Events" to get picture of desktop 1'],
            capture_output=True, text=True, check=True
        )
        output = result.stdout.strip()
        return Path(output) if output else None
    except Exception:
        return None


def main():
    print("=" * 60)
    print("NASA Astronomy Picture of the Day - Wallpaper Setter")
    print("=" * 60)

    # Backfill mode
    if len(sys.argv) > 1 and sys.argv[1] == "--backfill":
        days = int(sys.argv[2]) if len(sys.argv) > 2 else 30
        backfill(days)
        return

    # Configuration and options
    config = load_config()
    desktop_1_only = config.get("desktop_1_only", False)
    if "--desktop-1-only" in sys.argv:
        desktop_1_only = True
    elif "--all-desktops" in sys.argv:
        desktop_1_only = False

    state = load_wallpaper_state()

    # Shuffle / Random cached wallpaper mode
    if "--shuffle" in sys.argv or "--random" in sys.argv:
        print("\nPicking a random wallpaper from the cache...")
        current_wallpaper = get_current_desktop_1_wallpaper()
        image_path = pick_random_cached_wallpaper(exclude_paths=[current_wallpaper])
        if image_path is None:
            print("Error: No cached wallpapers available.")
            sys.exit(1)
        print(f"Selected cached wallpaper: {image_path.name}")
        set_macos_wallpaper(image_path, desktop_1_only=desktop_1_only,
                            apod_date=state.get('date') or datetime.now().strftime('%Y-%m-%d'),
                            shuffle=True)
        send_notification(f"NASA APOD (Shuffled: {image_path.name})", f"Set {image_path.name} as wallpaper.")
        return

    # Check for --force flag
    force_update = "--force" in sys.argv
    auto_backfill_days = get_auto_backfill_days(config)
    args = [
        arg for arg in sys.argv[1:]
        if arg not in (
            "--force", "--desktop-1-only", "--all-desktops", "--shuffle", "--random",
            "--auto-backfill", "--no-auto-backfill",
        ) and not arg.startswith("--auto-backfill=")
    ]

    # Get date from command line argument if provided
    date = None
    if args:
        date = args[0]
        print(f"Requesting APOD for date: {date}")

    today_str = datetime.now().strftime('%Y-%m-%d')

    if date is None and not force_update:
        cached_image = next(
            (path for path in cached_image_files() if path.stem == f"apod_{today_str}"),
            None,
        )
        if cached_image is not None:
            if desktop_1_only:
                current_wallpaper = get_current_desktop_1_wallpaper()
                if current_wallpaper and cached_image.resolve() == current_wallpaper.resolve():
                    print(f"Today's APOD ({today_str}) is already set as Desktop 1 wallpaper.")
                    if date is None:
                        auto_backfill(auto_backfill_days)
                    return
            print(f"Using the cached APOD for {today_str}.")
            set_macos_wallpaper(cached_image, desktop_1_only=desktop_1_only, apod_date=today_str)
            if date is None:
                auto_backfill(auto_backfill_days)
            return

    # Fetch APOD data (with fallback to yesterday if today isn't available)
    apod_data = fetch_apod_with_fallback(date, exit_on_error=False)
    if (date is None and apod_data and state.get('date')
            and apod_data.get('date', today_str) < state['date']):
        apod_data = None

    image_path = None
    low_resolution = False
    target_date = date or today_str
    apod_date = apod_data.get('date', target_date) if apod_data else state.get('date')

    if apod_data is not None:
        # Display info about APOD
        print(f"\nTitle: {apod_data.get('title', 'N/A')}")
        print(f"Date: {apod_data.get('date', 'N/A')}")
        print(f"Media Type: {apod_data.get('media_type', 'N/A')}")

        target_date = apod_data.get('date', target_date)

        # Check if it's an image (not a video)
        if apod_data.get('media_type') == 'image':
            image_path = download_apod_image(apod_data, target_date, exit_on_error=False)
            if image_path is None:
                print("Could not download today's APOD image.")
            elif is_low_resolution(image_dimensions(image_path)):
                prefix = "The requested" if date else "Today's"
                print(f"\n{prefix} APOD image is too small for this display.")
                image_path = None
                low_resolution = True
        else:
            prefix = "The requested" if date else "Today's"
            print(f"\n{prefix} APOD is not an image (it might be a video).")
            print(f"URL: {apod_data.get('url', 'N/A')}")
    else:
        print(f"Could not fetch APOD data{f' for {date}' if date else ''}.")

    used_cached_fallback = False
    reused_fallback = False
    if image_path is None:
        saved_primary = state.get('primary')
        if state.get('date') == apod_date and saved_primary:
            image_path = next((path for path in cached_image_files()
                               if str(path.resolve()) == saved_primary), None)
            reused_fallback = image_path is not None
        if image_path is None:
            print("\nSelect an older random wallpaper from the cache.")
            current_wallpaper = get_current_desktop_1_wallpaper()
            image_path = pick_random_cached_wallpaper(
                exclude_paths=[current_wallpaper],
                exclude_date=target_date,
            )
        if image_path is None:
            print("Error: No cached wallpapers available to use as fallback.")
            print("The wallpaper was not changed.")
            sys.exit(1)
        used_cached_fallback = True
        print(f"Selected cached wallpaper: {image_path.name}")
    else:
        cleanup_old_images()

    if desktop_1_only:
        current_wallpaper = get_current_desktop_1_wallpaper()
        if current_wallpaper and image_path.resolve() == current_wallpaper.resolve():
            if reused_fallback:
                if date is None:
                    auto_backfill(auto_backfill_days)
                return
            state.update(date=apod_date, primary=str(Path(image_path).resolve()))
            save_wallpaper_state(state)
            print(f"Desktop 1 already has {image_path.name} set.")
            if date is None:
                auto_backfill(auto_backfill_days)
            return

    set_macos_wallpaper(image_path, desktop_1_only=desktop_1_only, apod_date=apod_date)

    if reused_fallback:
        if date is None:
            auto_backfill(auto_backfill_days)
        return

    if used_cached_fallback:
        if apod_data and apod_data.get('media_type') != 'image':
            title = f"{apod_data.get('title', 'NASA APOD')} (Video - Cached Wallpaper)"
            description = apod_data.get('explanation') or f"Today's APOD is not an image. Set {image_path.name} from cache."
        elif low_resolution:
            title = f"{apod_data.get('title', 'NASA APOD')} (Low Resolution - Cached Wallpaper)"
            description = apod_data.get('explanation') or f"Today's APOD is too small. Set {image_path.name} from cache."
        elif apod_data:
            title = f"{apod_data.get('title', 'NASA APOD')} (Cached Wallpaper)"
            description = apod_data.get('explanation') or f"Download failed. Set {image_path.name} from cache."
        else:
            title = f"NASA APOD (Cached: {image_path.name})"
            description = "Could not fetch APOD. Set a random wallpaper from cache."

        send_notification(title, description)

        if apod_data and apod_data.get('explanation'):
            print("\n" + "=" * 60)
            print("Description:")
            print(apod_data.get('explanation'))
            print("=" * 60)
    else:
        title = apod_data.get('title', 'NASA APOD')
        description = apod_data.get('explanation', '')
        send_notification(title, description)

        print("\n" + "=" * 60)
        print("Description:")
        print(apod_data.get('explanation', 'N/A'))
        print("=" * 60)

    if date is None:
        auto_backfill(auto_backfill_days)


if __name__ == "__main__":
    main()
