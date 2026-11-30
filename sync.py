import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import requests

OWNER = "shmilyfuu"
REPO = "openhoyoshade-mirror"
API = f"https://gitee.com/api/v5/repos/{OWNER}/{REPO}"
UPSTREAM = "https://api.github.com/repos/DuolaD/HoYoShade/releases?per_page=100"
TOKEN = os.environ["GITEE_TOKEN"]
TIMEOUT = (15, 120)

def request(method, url, *, auth=False, allowed=(200,), **kwargs):
    if auth:
        kwargs["headers"] = {**kwargs.get("headers", {}), "Authorization": f"Bearer {TOKEN}"}
    response = requests.request(method, url, timeout=TIMEOUT, **kwargs)
    if response.status_code not in allowed:
        raise RuntimeError(f"{method} {url.split('?')[0]}: HTTP {response.status_code}")
    return response

def version(tag):
    m = re.fullmatch(r"[Vv](\d+)\.(\d+)\.(\d+)(?:-(?:Beta|beta)\.(\d+))?", tag)
    if not m:
        return None
    a,b,c,d = m.groups()
    return int(a),int(b),int(c), d is None, int(d or 0)

def download(url, dest):
    with request("GET", url, stream=True) as r, dest.open("wb") as f:
        for chunk in r.iter_content(1024 * 1024):
            f.write(chunk)

def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

def git_push():
    # Use an ephemeral credential helper; the token is never stored in repository config.
    with tempfile.TemporaryDirectory() as d:
        helper = Path(d)/"askpass"
        helper.write_text('#!/bin/sh\ncase "$1" in *Username*) echo oauth2;; *) printf "%s\\n" "$GITEE_TOKEN";; esac\n')
        helper.chmod(0o700)
        subprocess.run(["git","push",f"https://gitee.com/{OWNER}/{REPO}.git","HEAD:refs/heads/main"],check=True,
                       env={**os.environ,"GIT_ASKPASS":str(helper),"GIT_TERMINAL_PROMPT":"0"})

def main():
    releases = request("GET", UPSTREAM, headers={"Authorization":f"Bearer {os.environ['GH_TOKEN']}","Accept":"application/vnd.github+json"}).json()
    candidates = []
    for release in releases:
        tag = release["tag_name"]
        v = version(tag)
        if release.get("draft") or v is None:
            continue
        name = f"OpenHoYoShade-{tag}.zip"
        assets = {a["name"]: a for a in release["assets"]}
        if name in assets and name+".sha256" in assets:
            candidates.append((v, tag, name, assets))
    if not candidates:
        raise RuntimeError("No supported upstream OpenHoYoShade release")
    _, tag, name, assets = max(candidates, key=lambda a:a[0])
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        for n in (name, name+".sha256"):
            download(assets[n]["browser_download_url"], root/n)
        expected = (root/(name+".sha256")).read_text(encoding="utf-8-sig").split()[0].lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected) or digest(root/name)!=expected:
            raise RuntimeError("Upstream checksum mismatch")
        # Synchronize source before creating a tag on Gitee.
        git_push()
        r = request("GET", f"{API}/releases/tags/{tag}", auth=True, allowed=(200,404))
        if r.status_code==404:
            release = request("POST", f"{API}/releases", auth=True, allowed=(200,201), json={
                "tag_name":tag,"target_commitish":"main","name":f"OpenHoYoShade {tag}",
                "body":f"非官方镜像。上游：https://github.com/DuolaD/HoYoShade/releases/tag/{tag}\n原始发行包及校验文件。","prerelease":False
            }).json()
        else:
            release = r.json()
        endpoint = f"{API}/releases/{release['id']}/attach_files"
        existing = {a["name"]:a for a in request("GET", endpoint, auth=True).json()}
        for n in (name, name+".sha256"):
            if n in existing:
                test = root/("verify-"+n)
                download(existing[n]["browser_download_url"], test)
                if digest(test) != digest(root/n):
                    raise RuntimeError("Existing immutable attachment differs; inspect manually")
            else:
                with (root/n).open("rb") as f:
                    request("POST", endpoint, auth=True, allowed=(200,201), files={"file":(n,f)})
        files = {a["name"]:a for a in request("GET",endpoint,auth=True).json()}
        for n in (name, name+".sha256"):
            download(files[n]["browser_download_url"],root/("public-"+n))
            if digest(root/("public-"+n))!=digest(root/n):
                raise RuntimeError("Public mirror verification failed")
        manifest = {"tag":tag,"name":name,"sha256":expected,"size":(root/name).stat().st_size,
                    "url":files[name]["browser_download_url"],
                    "checksum_url":files[name+".sha256"]["browser_download_url"]}
        Path("latest.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        subprocess.run(["git","add","latest.json"],check=True)
        if subprocess.run(["git","diff","--cached","--quiet"]).returncode:
            subprocess.run(["git","commit","-m",f"Mirror {tag}"],check=True)
            subprocess.run(["git","push","origin","HEAD:main"],check=True)
        git_push()
        print(f"Verified and published {tag} ({manifest['size']} bytes)")
        # Keep the three newest mirrored releases; only remove releases created by this workflow.
        all_releases=request("GET",f"{API}/releases?per_page=100",auth=True).json()
        managed=[r for r in all_releases if version(r.get("tag_name","")) is not None and
                 str(r.get("body","")).startswith("非官方镜像。上游：https://github.com/DuolaD/HoYoShade/releases/tag/")]
        for old in sorted(managed,key=lambda r:version(r["tag_name"]),reverse=True)[3:]:
            request("DELETE",f"{API}/releases/{old['id']}",auth=True,allowed=(200,204))

if __name__=="__main__":
    main()
