import hashlib, io, json, os, shutil, sys, tempfile, zipfile, subprocess, importlib, re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional
from urllib.request import urlopen, Request

REGISTRY_INDEX_URL = "https://github.com/CBI-PITT/mesospim_plugin_registry/blob/main/index.json"
GITHUB_USER_CONTENT_URL = "https://raw.githubusercontent.com"
GITHUB_URL_TO_FILE_STRING = "refs/heads/main"

PLUGINS_DIR = Path(os.getenv("MESOSPIM_PLUGINS_DIR", Path.home() / ".mesospim" / "plugins"))

def github_to_raw(url: str) -> str:
    """
    Convert a standard GitHub file URL to a raw.githubusercontent.com URL.

    Example:
        https://github.com/user/repo/blob/main/path/to/file.txt
        -> https://raw.githubusercontent.com/user/repo/main/path/to/file.txt
    """

    # If it's already a raw.githubusercontent.com URL, do nothing
    if "raw.githubusercontent.com" in url:
        return url

    pattern = r"https://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.*)"
    match = re.match(pattern, url)
    if not match:
        raise ValueError("URL is not a valid GitHub file URL: " + url)

    user, repo, branch, path = match.groups()
    return f"https://raw.githubusercontent.com/{user}/{repo}/{branch}/{path}"


def convert_github_url_to_raw(url: str) -> str:
    path_parts = Path(url).parts
    if 'raw.' in path_parts[1]:
        return url
    parts = path_parts[2:-3] # Remove "https://", "github.com" ... "blob", branch, filename
    name = path_parts[-1] # filename
    parts = "/".join(parts)
    raw_url = f"{GITHUB_USER_CONTENT_URL}/{parts}/{GITHUB_URL_TO_FILE_STRING}/{name}"
    return raw_url


@dataclass
class PluginIndexItem:
    slug: str
    name: str
    summary: str
    version: str
    manifest_url: str

@dataclass
class PluginManifest:
    schema_version: int
    slug: str
    name: str
    description: str
    author: str
    license: str
    homepage: str
    source: dict
    entry: dict
    dependencies: dict

def _http_get(url: str) -> bytes:
    req = Request(url, headers={"User-Agent": "mesospim-plugin-manager/1.0"})
    with urlopen(req) as r:
        return r.read()

def _sha256(data: bytes) -> str:
    h = hashlib.sha256()
    h.update(data)
    return h.hexdigest()

def load_index(url: str = REGISTRY_INDEX_URL) -> List[PluginIndexItem]:
    # url = convert_github_url_to_raw(url)
    url = github_to_raw(url)
    data = json.loads(_http_get(url).decode("utf-8"))
    out = []
    for p in data["plugins"]:
        out.append(PluginIndexItem(**p))
    return out

def list_available_plugins(index) -> List[dict]:
    out = []
    for item in index:
        out.append(item.name)
    return out

def get_manifest_from_plugin_name(index: List[PluginIndexItem], plugin_name: str) -> Optional[PluginIndexItem]:
    for item in index:
        if item.name == plugin_name:
            return load_manifest(item.manifest_url)
    return None

def load_manifest(manifest_url: str) -> PluginManifest:
    data = json.loads(_http_get(manifest_url).decode("utf-8"))
    return PluginManifest(**data)

def _ensure_dir(p: Path):
    p.mkdir(parents=True, exist_ok=True)

def _pip_install(requirements: List[str], target_env: Optional[Path] = None):
    if not requirements:
        return
    cmd = [sys.executable, "-m", "pip", "install"]
    if target_env is not None:
        # Option A: use --target to install into plugin folder
        cmd += ["--upgrade", "--target", str(target_env)]
    cmd += requirements
    subprocess.check_call(cmd)

def install_plugin(slug: str, version: Optional[str] = None, registry_url: str = REGISTRY_INDEX_URL) -> Path:
    _ensure_dir(PLUGINS_DIR)
    idx = load_index(registry_url)
    item = next((p for p in idx if p.slug == slug), None)
    if not item:
        raise RuntimeError(f"Plugin '{slug}' not found in registry")
    mf = load_manifest(item.manifest_url)
    if version and version != mf.source.get("ref"):
        raise RuntimeError(f"Requested version {version} != manifest ref {mf.source.get('ref')}")

    install_dir = PLUGINS_DIR / slug
    if install_dir.exists():
        shutil.rmtree(install_dir)
    _ensure_dir(install_dir)

    # Fetch source
    if mf.source["type"] == "archive":
        archive_url = mf.source["archive"]
        blob = _http_get(archive_url)
        if "sha256" in mf.source:
            calc = _sha256(blob)
            if calc.lower() != mf.source["sha256"].lower():
                raise RuntimeError(f"SHA256 mismatch for {slug}: got {calc}, expected {mf.source['sha256']}")
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            # Extract into src/
            src_dir = install_dir / "src"
            _ensure_dir(src_dir)
            top_prefix = None
            # Unpack and flatten single top-level folder, typical for GitHub archives
            for n in zf.namelist():
                if n.endswith("/"):
                    continue
                if top_prefix is None:
                    top_prefix = n.split("/")[0] + "/"
                rel = n[len(top_prefix):] if n.startswith(top_prefix) else n
                target = src_dir / rel
                _ensure_dir(target.parent)
                with zf.open(n) as zfi, open(target, "wb") as out:
                    shutil.copyfileobj(zfi, out)
    elif mf.source["type"] == "git":
        repo = mf.source["repo"]
        ref = mf.source.get("ref", "main")
        subprocess.check_call(["git", "clone", "--depth", "1", "--branch", ref, f"https://github.com/{repo}.git", str(install_dir / "src")])
        subdir = mf.source.get("subdir")
        if subdir:
            # Move the subdir up to src root
            root = install_dir / "src"
            tmp = install_dir / "_tmp_subdir"
            shutil.move(str(root / subdir), str(tmp))
            shutil.rmtree(root)
            tmp.rename(root)
    elif mf.source["type"] == "pypi":
        pkg = mf.source["package"]
        ver = mf.source.get("version")
        target = install_dir / "site"
        _ensure_dir(target)
        req = [f"{pkg}=={ver}"] if ver else [pkg]
        _pip_install(req, target_env=target)
    else:
        raise RuntimeError(f"Unknown source.type: {mf.source['type']}")

    # Save manifest + install metadata
    (install_dir / "manifest.json").write_text(json.dumps(mf.__dict__, indent=2))
    (install_dir / "INSTALLED.json").write_text(json.dumps({
        "slug": mf.slug,
        "version": mf.source.get("ref") or mf.source.get("version") or "unknown",
        "installed_at": __import__("datetime").datetime.utcnow().isoformat() + "Z",
        "source": mf.source,
    }, indent=2))

    # Dependencies
    pydeps = mf.dependencies.get("python", [])
    if pydeps:
        # Install into app env (simplest) or use per-plugin --target as shown above
        _pip_install(pydeps)

    return install_dir

def discover_installed() -> List[dict]:
    if not PLUGINS_DIR.exists():
        return []
    out = []
    for d in PLUGINS_DIR.iterdir():
        if not d.is_dir():
            continue
        meta = d / "INSTALLED.json"
        if meta.exists():
            out.append(json.loads(meta.read_text()))
    return sorted(out, key=lambda x: x["slug"])

def load_plugin(slug: str):
    """Dynamically import plugin entry point."""
    base = PLUGINS_DIR / slug
    manifest = json.loads((base / "manifest.json").read_text())
    entry = manifest["entry"]["python"]  # e.g. "my_plugin.main:Plugin"
    module_path, obj_name = entry.split(":")
    # Ensure src on sys.path
    src_dir = base / "src"
    site_dir = base / "site"
    for p in [src_dir, site_dir]:
        if p.exists() and str(p) not in sys.path:
            sys.path.insert(0, str(p))
    mod = importlib.import_module(module_path)
    return getattr(mod, obj_name)

if __name__ == "__main__":
    index = load_index()
    plugin_list = list_available_plugins(index)
    manifest = get_manifest_from_plugin_name(index,plugin_list[0])
    print(manifest)