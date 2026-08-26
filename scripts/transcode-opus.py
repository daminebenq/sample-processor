#!/usr/bin/env python3
"""Transcode WAV→Opus for zmmac1 libraries using Contents API for downloads."""
import argparse, base64, json, os, re, shutil, subprocess, sys, time, urllib.request, urllib.error, urllib.parse
from pathlib import Path
from datetime import datetime, timezone

ZMMAC1_TOKEN = os.environ.get("ZMMAC1_TOKEN", "")
GH_TOKEN = os.environ.get("GH_TOKEN", "")
OWNER = "zulfikarbarbora-outl"
WORK = Path("/tmp/transcode-work")
OUTPUT = Path("output")

def gh_api(url, token, method="GET", data=None, timeout=30):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "transcode/1.0"}
    if data:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode()
    else:
        body = None
    req = urllib.request.Request(url, method=method, headers=headers, data=body)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                content = r.read()
                return json.loads(content) if content else {}
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {"error": "not_found"}
            if attempt < 2:
                time.sleep(2)
                continue
            return {"error": f"HTTP {e.code}"}
        except Exception as e:
            if attempt < 2:
                time.sleep(2)
                continue
            return {"error": str(e)}

def download_via_api(repo, file_path, token, timeout=120):
    """Download a file via GitHub Contents API (handles auth + spaces)."""
    encoded = urllib.parse.quote(file_path)
    url = f"https://api.github.com/repos/zmmac1/{repo}/contents/{encoded}"
    headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github+json", "User-Agent": "transcode/1.0"}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read())
    return base64.b64decode(data["content"])

def transcode_wav_to_opus(wav_path, opus_path):
    r = subprocess.run(
        ["ffmpeg", "-y", "-i", str(wav_path), "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-vn", str(opus_path)],
        capture_output=True, timeout=60)
    return r.returncode == 0 and opus_path.exists() and opus_path.stat().st_size > 200

def git_push(push_dir, repo_name, token, commit_msg, owner=OWNER, branch="main"):
    repo_url = f"https://{token}@github.com/{owner}/{repo_name}.git"
    clone_dir = WORK / f"{repo_name}-clone"
    if clone_dir.exists():
        shutil.rmtree(clone_dir)
    r = subprocess.run(["git", "clone", "--depth", "1", repo_url, str(clone_dir)], capture_output=True, timeout=300)
    if r.returncode != 0:
        clone_dir.mkdir(parents=True)
        subprocess.run(["git", "init"], cwd=clone_dir, capture_output=True)
        subprocess.run(["git", "checkout", "-b", branch], cwd=clone_dir, capture_output=True)
    subprocess.run(["git", "config", "user.name", "gha-processor"], cwd=clone_dir, capture_output=True)
    subprocess.run(["git", "config", "user.email", "gha-processor@users.noreply.github.com"], cwd=clone_dir, capture_output=True)
    for item in push_dir.iterdir():
        dest = clone_dir / item.name
        if item.is_file():
            shutil.copy2(item, dest)
        elif item.is_dir():
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(item, dest)
    subprocess.run(["git", "add", "-A"], cwd=clone_dir, capture_output=True)
    subprocess.run(["git", "commit", "-m", commit_msg], cwd=clone_dir, capture_output=True, text=True)
    for attempt in range(3):
        r = subprocess.run(["git", "push", repo_url, branch], cwd=clone_dir, capture_output=True, text=True, timeout=600)
        if r.returncode == 0:
            return True
        time.sleep(5)
    return False

def ensure_repo_exists(repo_name, token, owner=OWNER, private=False):
    info = gh_api(f"https://api.github.com/repos/{owner}/{repo_name}", token)
    if "error" not in info:
        return True
    result = gh_api("https://api.github.com/user/repos", token, method="POST",
                    data={"name": repo_name, "description": "Opus 48k previews", "private": private, "auto_init": True})
    return "error" not in result

def process_zmmac1_lib(lib_id, lossless_repo, opus_repo_name):
    print(f"\n=== Processing {lib_id} ===", flush=True)
    print(f"  Source: zmmac1/{lossless_repo}", flush=True)
    print(f"  Target: {OWNER}/{opus_repo_name}", flush=True)

    work_dir = WORK / lib_id
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)

    # Get repo tree
    z_headers = {"Authorization": f"token {ZMMAC1_TOKEN}", "Accept": "application/vnd.github+json", "User-Agent": "transcode/1.0"}
    req = urllib.request.Request(f"https://api.github.com/repos/zmmac1/{lossless_repo}/git/trees/main?recursive=1")
    for k, v in z_headers.items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=60) as r:
        tree = json.loads(r.read())

    wav_files = [t for t in tree.get("tree", []) if t.get("path", "").endswith((".wav", ".flac", ".aif", ".aiff"))]
    print(f"  Found {len(wav_files)} audio files", flush=True)

    if not wav_files:
        print(f"  No audio files found!", flush=True)
        return False

    # Ensure opus repo exists
    if not ensure_repo_exists(opus_repo_name, GH_TOKEN):
        print(f"  Failed to create opus repo {opus_repo_name}", flush=True)
        return False

    # Download + transcode each file
    opus_dir = work_dir / "opus"
    opus_dir.mkdir()
    total_transcoded = 0

    for i, entry in enumerate(wav_files, 1):
        wav_path = entry["path"]
        filename = Path(wav_path).name

        # Download via raw.githubusercontent.com (handles large files)
        import urllib.parse as up
        dl_url = f"https://raw.githubusercontent.com/zmmac1/{lossless_repo}/main/{up.quote(wav_path)}"
        try:
            dl_headers = {"Authorization": f"token {ZMMAC1_TOKEN}", "User-Agent": "transcode/1.0"}
            req = urllib.request.Request(dl_url, headers=dl_headers)
            with urllib.request.urlopen(req, timeout=120) as r:
                wav_data = r.read()
        except Exception as e:
            print(f"    [{i}/{len(wav_files)}] download failed: {wav_path}: {e}", flush=True)
            continue

        wav_dest = work_dir / filename
        wav_dest.write_bytes(wav_data)

        # Transcode
        opus_name = Path(filename).stem.replace(" ", "_").replace("/", "_") + ".opus"
        opus_path = opus_dir / opus_name
        if transcode_wav_to_opus(wav_dest, opus_path):
            total_transcoded += 1

        # Delete WAV to save disk
        wav_dest.unlink(missing_ok=True)

        if i % 50 == 0:
            print(f"    [{i}/{len(wav_files)}] transcoded {total_transcoded}", flush=True)
            # Check disk space
            disk_free = shutil.disk_usage("/").free / (1024**3)
            print(f"    disk free: {disk_free:.1f} GB", flush=True)

    print(f"  Transcoded: {total_transcoded}/{len(wav_files)}", flush=True)

    if total_transcoded == 0:
        return False

    # Create index.json + README
    total_size = sum(f.stat().st_size for f in opus_dir.iterdir() if f.suffix == ".opus")
    (opus_dir / "index.json").write_text(json.dumps({
        "library": lib_id, "format": "opus", "fileCount": total_transcoded,
        "totalSizeBytes": total_size, "generatedAt": datetime.now(timezone.utc).isoformat(),
    }, indent=2) + "\n")
    (opus_dir / "README.md").write_text(f"# {lib_id} (Opus 48k)\n\n- **Files**: {total_transcoded}\n- **Source**: zmmac1/{lossless_repo}\n")

    # Push
    print(f"  Pushing {total_transcoded} opus files to {opus_repo_name}...", flush=True)
    ok = git_push(opus_dir, opus_repo_name, GH_TOKEN, f"feat: {lib_id} opus previews ({total_transcoded} files)")
    if not ok:
        print(f"  Push failed!", flush=True)
        return False

    print(f"  Done: {total_transcoded} opus files pushed", flush=True)
    return True

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lib-id", required=True)
    parser.add_argument("--lossless-repo", required=True)
    parser.add_argument("--opus-repo", required=True)
    args = parser.parse_args()

    WORK.mkdir(parents=True, exist_ok=True)
    OUTPUT.mkdir(exist_ok=True)

    if not ZMMAC1_TOKEN:
        print("ERROR: ZMMAC1_TOKEN not set", file=sys.stderr)
        return 1
    if not GH_TOKEN:
        print("ERROR: GH_TOKEN not set", file=sys.stderr)
        return 1

    ok = process_zmmac1_lib(args.lib_id, args.lossless_repo, args.opus_repo)
    results = {"lib_id": args.lib_id, "success": ok}
    (OUTPUT / "results.json").write_text(json.dumps(results, indent=2) + "\n")
    return 0 if ok else 1

if __name__ == "__main__":
    sys.exit(main())
