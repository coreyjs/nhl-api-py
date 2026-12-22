"""Discover api-web.nhle.com endpoints used by nhl.com and compare them with nhlpy.

nhl.com's stats pages are a webpack/React app served from wsr.nhle.com, and its source maps
are public. This script downloads the main bundle, every lazy-loaded chunk's source map, and
pulls the original TypeScript out of them. It then finds every call to the site's api-web fetch
hooks, works out the API version (v1 by default, or ``API_VERSION.Vn``), and reports which
endpoints nhlpy does not call yet.

This is a maintainer tool and is not shipped in the PyPI package.

Usage:
    poetry run python scripts/discover_endpoints.py               # endpoints missing from nhlpy
    poetry run python scripts/discover_endpoints.py --all         # every endpoint the site uses
    poetry run python scripts/discover_endpoints.py --json        # machine-readable output
    poetry run python scripts/discover_endpoints.py --save-sources /tmp/nhl-src   # dump site source

The site's source also documents response shapes. With ``--save-sources``, look at the
``types.ts`` / component files next to each ``api.ts`` listed in the output.
"""

import argparse
import ast
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Set, Tuple

import httpx

PLAYER_PAGE = "https://www.nhl.com/player/connor-mcdavid-8478402"
MAIN_BUNDLE_RE = re.compile(r"https://wsr\.nhle\.com/static/js/main\.bundle\.js[^\"' ]*")
# Webpack's chunk filename function, e.g. i.u=e=>"js/"+({493:"PlayoffsBracket",...}[e]||e)+"."+{104:"2b8f..."}[e]+".bundle.js"
CHUNK_FN_RE = re.compile(r'"js/"\+\(\{(?P<names>[^}]*)\}\[e\]\|\|e\)\+"\."\+\{(?P<hashes>[^}]*)\}\[e\]\+"\.bundle\.js"')
# Fetch hooks in the site's source that hit api-web (see src/core/api.ts). Hooks that wrap these and
# forward an endpoint argument (e.g. useFetchGameCenterData, useComparisonQuery) are found automatically.
BASE_API_HOOKS = ("useFetchLeagueData", "useFetchSharedLeagueData")
HOOK_DEF_RE = re.compile(r"\bconst\s+(use\w+)\s*=")
API_VERSION_RE = re.compile(r"API_VERSION\.(V\d+)")
API_VERSION_ENUM_RE = re.compile(r"\b(V\d+)\s*:\s*['\"](v\d+)['\"]")
# String literals in nhlpy that look like an api-web resource path (no spaces, so docstrings are skipped).
RESOURCE_RE = re.compile(r"[a-z][\w\-./{}]*")

NHLPY_API_DIR = Path(__file__).resolve().parent.parent / "nhlpy" / "api"
HEADERS = {"User-Agent": "nhl-api-py endpoint discovery (https://github.com/coreyjs/nhl-api-py)"}


@dataclass
class SiteEndpoint:
    version: str
    path: str
    source: str
    covered: bool = False


def fetch(client: httpx.Client, url: str) -> str:
    response = client.get(url)
    response.raise_for_status()
    return response.text


def chunk_urls(main_bundle_url: str, main_js: str) -> List[str]:
    """Builds the URL of every lazy-loaded chunk from webpack's chunk filename function."""
    match = CHUNK_FN_RE.search(main_js)
    if not match:
        raise RuntimeError("Could not find webpack chunk map in main bundle; the site build may have changed.")
    names = dict(re.findall(r'(\d+):"([^"]+)"', match.group("names")))
    hashes = dict(re.findall(r'(\d+):"([0-9a-f]+)"', match.group("hashes")))
    base = main_bundle_url.split("/js/main.bundle.js")[0]
    return [
        f"{base}/js/{names.get(chunk_id, chunk_id)}.{chunk_hash}.bundle.js" for chunk_id, chunk_hash in hashes.items()
    ]


def site_sources(client: httpx.Client) -> Dict[str, str]:
    """Returns {source path: original source} for the site's own (non node_modules) code."""
    page = fetch(client, PLAYER_PAGE)
    match = MAIN_BUNDLE_RE.search(page)
    if not match:
        raise RuntimeError(f"Could not find the wsr.nhle.com main bundle on {PLAYER_PAGE}")
    main_url = match.group(0)
    main_js = fetch(client, main_url)

    bundle_urls = [main_url.split("?")[0]] + chunk_urls(main_url, main_js)
    print(f"Fetching source maps for {len(bundle_urls)} bundles...", file=sys.stderr)

    sources: Dict[str, str] = {}
    for url in bundle_urls:
        try:
            source_map = json.loads(fetch(client, f"{url}.map"))
        except (httpx.HTTPError, json.JSONDecodeError) as e:
            print(f"  skipping {url}.map: {e}", file=sys.stderr)
            continue
        for path, content in zip(source_map.get("sources", []), source_map.get("sourcesContent") or []):
            if content is None or "node_modules" in path:
                continue
            sources[re.sub(r"^webpack://[^/]*/", "", path).lstrip("./")] = content
    return sources


def read_template_literal(text: str, start: int) -> Tuple[str, int]:
    """Reads a JS template literal starting at the opening backtick, replacing each ${...} with {name}.

    Handles nested template literals inside ${...}. Simple expressions (``id``, ``args.year``) become
    ``{id}`` / ``{year}``; anything more complex becomes ``{...}``.
    """
    out, i = [], start + 1
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            out.append(text[i : i + 2])
            i += 2
        elif ch == "`":
            return "".join(out), i + 1
        elif text.startswith("${", i):
            depth, j = 1, i + 2
            while depth:
                if text[j] == "`":
                    _, j = read_template_literal(text, j)
                    continue
                depth += {"{": 1, "}": -1}.get(text[j], 0)
                j += 1
            expr = text[i + 2 : j - 1].strip()
            simple = re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", expr)
            out.append("{" + (expr.split(".")[-1] if simple else "...") + "}")
            i = j
        else:
            out.append(ch)
            i += 1
    raise ValueError("Unterminated template literal")


def call_text(text: str, open_paren: int) -> str:
    """Returns the argument text of a call, from its opening parenthesis to the matching close."""
    depth, i = 0, open_paren
    while i < len(text):
        if text[i] == "`":
            _, i = read_template_literal(text, i)
            continue
        depth += {"(": 1, ")": -1}.get(text[i], 0)
        i += 1
        if depth == 0:
            break
    return text[open_paren + 1 : i - 1]


def hook_calls(content: str, hooks: Dict[str, str]) -> Iterator[Tuple[int, str, str]]:
    """Yields (position, hook default version, argument text) for each call to one of ``hooks``."""
    pattern = re.compile(r"\b(" + "|".join(map(re.escape, hooks)) + r")\s*(?:<[^>(]*>)?\s*\(")
    for match in pattern.finditer(content):
        yield match.start(), hooks[match.group(1)], call_text(content, match.end() - 1).strip()


def api_hooks(sources: Dict[str, str]) -> Dict[str, str]:
    """Returns {hook name: default API version} for the base hooks plus every hook that wraps one.

    A wrapper is a ``const useX = ...`` whose body calls a known hook with a variable endpoint.
    """
    hooks = {name: "v1" for name in BASE_API_HOOKS}
    while True:
        new = {}
        for path, content in sources.items():
            if path.endswith("core/api.ts"):
                continue
            for pos, default, args in hook_calls(content, hooks):
                if args[:1] in "`'\"":
                    continue
                definitions = list(HOOK_DEF_RE.finditer(content, 0, pos))
                if definitions and definitions[-1].group(1) not in hooks:
                    version_match = API_VERSION_RE.search(args)
                    new[definitions[-1].group(1)] = version_match.group(1).lower() if version_match else default
        if not new:
            return hooks
        hooks.update(new)


def site_endpoints(sources: Dict[str, str]) -> List[SiteEndpoint]:
    hooks = api_hooks(sources)
    found: Dict[Tuple[str, str], SiteEndpoint] = {}
    for path, content in sorted(sources.items()):
        if path.endswith("core/api.ts"):
            continue  # hook definitions, not calls
        for _, default, args in hook_calls(content, hooks):
            if args.startswith("`"):
                endpoint, _ = read_template_literal(args, 0)
            elif args[:1] in "'\"":
                endpoint = args[1 : args.index(args[0], 1)]
            else:
                continue  # a wrapper hook forwarding its endpoint argument
            version_match = API_VERSION_RE.search(args)
            version = version_match.group(1).lower() if version_match else default
            key = (version, endpoint)
            if key not in found:
                found[key] = SiteEndpoint(version=version, path=endpoint, source=path)
    return sorted(found.values(), key=lambda e: (e.version, e.path))


def match_key(version: str, path: str) -> Tuple[str, Tuple[str, ...]]:
    """Reduces a path to (version, static segments), ignoring placeholders, 'now' and query strings.

    ``player/{id}/game-log/{...}`` and ``player/{player_id}/game-log/now`` both become
    ``("v2", ("player", "game-log"))``.
    """
    path = re.sub(r"\{[^}]*\}", "*", path.split("?")[0])
    segments = tuple(s for s in path.strip("/").split("/") if s and "*" not in s and s != "now")
    return version, segments


def nhlpy_endpoints() -> Set[Tuple[str, Tuple[str, ...]]]:
    """Collects (version, static segments) for every api-web resource string in nhlpy/api."""
    keys = set()
    for py_file in NHLPY_API_DIR.glob("*.py"):
        tree = ast.parse(py_file.read_text())
        for func in ast.walk(tree):
            if not isinstance(func, ast.FunctionDef):
                continue
            versions = {
                node.attr.rsplit("_", 1)[-1].lower()
                for node in ast.walk(func)
                if isinstance(node, ast.Attribute) and node.attr.startswith("API_WEB_V")
            }
            for node in ast.walk(func):
                template = _string_template(node)
                if template and RESOURCE_RE.fullmatch(template):
                    for version in versions:
                        keys.add(match_key(version, template))
    return keys


def _string_template(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{...}" for v in node.values)
    return None


def api_versions(sources: Dict[str, str]) -> Dict[str, str]:
    for path, content in sources.items():
        if path.endswith("core/api.ts"):
            return dict(API_VERSION_ENUM_RE.findall(content))
    return {}


def save_sources(sources: Dict[str, str], out_dir: Path) -> None:
    for path, content in sources.items():
        dest = out_dir / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content)
    print(f"Saved {len(sources)} source files to {out_dir}", file=sys.stderr)


def report(endpoints: List[SiteEndpoint], versions: Dict[str, str], show_all: bool) -> Iterator[str]:
    yield f"API versions defined by the site: {', '.join(versions.values()) or 'unknown'}"
    if set(versions.values()) - {"v1", "v2"}:
        yield "  ** New API version found; check Endpoint in nhlpy/http_client.py **"
    shown = endpoints if show_all else [e for e in endpoints if not e.covered]
    covered = sum(e.covered for e in endpoints)
    yield f"{len(endpoints)} api-web endpoints used by nhl.com, {covered} covered by nhlpy, {len(endpoints) - covered} not."
    yield ""
    for e in shown:
        mark = "x" if e.covered else " "
        yield f"[{mark}] {e.version}/{e.path.lstrip('/')}"
        yield f"      {e.source}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--all", action="store_true", help="show covered endpoints too")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--save-sources", type=Path, metavar="DIR", help="write the site's source files to DIR")
    args = parser.parse_args()

    with httpx.Client(headers=HEADERS, timeout=30, follow_redirects=True) as client:
        sources = site_sources(client)
    if args.save_sources:
        save_sources(sources, args.save_sources)

    endpoints = site_endpoints(sources)
    covered_keys = nhlpy_endpoints()
    for e in endpoints:
        e.covered = match_key(e.version, e.path) in covered_keys

    if args.json:
        print(json.dumps({"api_versions": api_versions(sources), "endpoints": [asdict(e) for e in endpoints]}, indent=2))
    else:
        print("\n".join(report(endpoints, api_versions(sources), args.all)))


if __name__ == "__main__":
    main()
