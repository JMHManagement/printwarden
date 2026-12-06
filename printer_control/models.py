"""Fetches model files from links into the server's model folder.

The download runs on the home server and is triggered by Claude, so it is fenced in: public
https addresses only (never something inside the home network), model file types only, and a
size cap.
"""
import ipaddress
import re
import socket
import urllib.parse
import zipfile
from pathlib import Path

import httpx

from .bambu import PrinterError
from .slicer import MODEL_TYPES, safe_name

MAX_BYTES = 200 * 1024 * 1024
MAX_REDIRECTS = 5
MAX_MODEL_FILES = 12            # from one model page: more than this, the owner picks the files by hand

# A model's web page rather than a file. Printables has a public API that gives each file's download
# link, so its pages resolve to the files. MakerWorld hands files only to signed-in accounts: it is
# recognised: downloaded only through makerworld.py with the owner's own signed-in token, otherwise explained.
PRINTABLES = re.compile(r"^https://(?:www\.)?printables\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?model/(\d+)(?:[-/?#].*)?$", re.I)
MAKERWORLD = re.compile(r"^https://(?:[a-z0-9-]+\.)?makerworld\.(?:com|cn)(?:/|$)", re.I)
PRINTABLES_API = "https://api.printables.com/graphql/"
MAKERWORLD_MESSAGE = ("MakerWorld only gives files to signed-in accounts, and no account is signed in on the printer "
                      "service (dashboard: Printer, Settings, MakerWorld). Or choose Download (3MF) on the model's "
                      "page in your browser and drop the file into New job here.")
PROFILE_QUERY = ("query PrintProfile($id: ID!) { print(id: $id) { id name stls { id name fileSize } } }")
LINK_QUERY = ("mutation GetDownloadLink($id: ID!, $modelId: ID!, $fileType: DownloadFileTypeEnum!, "
              "$source: DownloadSourceEnum!) { getDownloadLink(id: $id, printId: $modelId, fileType: $fileType, "
              "source: $source) { ok errors { field messages } output { link ttl } } }")


def check_public(url: str, resolve=socket.getaddrinfo) -> None:
    """Refuse anything that isn't https to a public address."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise PrinterError("Only https links can be downloaded.")
    try:
        addresses = {info[4][0] for info in resolve(parts.hostname, parts.port or 443)}
    except OSError as e:
        raise PrinterError(f"Couldn't find {parts.hostname}.") from e
    for address in addresses:
        if not ipaddress.ip_address(address.split("%")[0]).is_global:
            raise PrinterError("That link points inside a private network; not downloading it.")


def name_from(url: str, disposition: str) -> str:
    if "filename=" in disposition:
        return safe_name(disposition.split("filename=")[-1].strip('"; '))
    return safe_name(urllib.parse.unquote(urllib.parse.urlsplit(url).path) or "model")


def _graphql(client, operation: str, query: str, variables: dict) -> dict:
    check_public(PRINTABLES_API)
    try:
        response = client.post(PRINTABLES_API, json={"operationName": operation, "query": query, "variables": variables})
        body = response.json()
    except ValueError:
        raise PrinterError("Printables sent an answer that can't be read.") from None
    if response.status_code != 200 or not isinstance(body, dict):
        raise PrinterError(f"Printables answered {response.status_code}.")
    if body.get("errors"):
        raise PrinterError("Printables: " + str((body["errors"][0] or {}).get("message", "an error"))[:150])
    return body.get("data") or {}


class _Budget:
    """The bytes one fetch (a whole model page, with all its files and any zips) may write in total."""

    def __init__(self, total: int):
        self.remaining = total
        self.written: list = []             # files created, so a refused fetch can take them all back

    def spend(self, n: int) -> None:
        self.remaining -= n
        if self.remaining < 0:
            raise PrinterError("That is over 200 MB in total; not downloading it.")


def _model_files(info: dict) -> list:
    """The model files in a Printables answer, or PrinterError for data this program can't trust."""
    try:
        files = []
        for f in info.get("stls") or []:
            if not isinstance(f, dict) or not isinstance(f.get("name"), str):
                raise ValueError("entry")
            if not str(f["name"]).lower().endswith(MODEL_TYPES):
                continue
            size = int(f.get("fileSize") or 0)
            if size < 0 or not str(f["id"]).strip():
                raise ValueError("size or id")
            files.append({"id": str(f["id"]), "name": f["name"], "size": size})
        return files
    except (TypeError, ValueError, KeyError, AttributeError):
        raise PrinterError("Printables sent a list of files this program can't read.") from None


def _printables(model_id: str, folder: Path, client, budget: "_Budget") -> list[str]:
    """The model files of a Printables page, downloaded through the links its public API gives."""
    info = _graphql(client, "PrintProfile", PROFILE_QUERY, {"id": model_id}).get("print")
    if not info or not isinstance(info, dict):
        raise PrinterError(f"Printables has no model {model_id}.")
    files = _model_files(info)
    title = str(info.get("name") or model_id)[:60]
    if not files:
        raise PrinterError(f"{title} has no model files to download here (only G-code or other files). "
                           "Download one from its page and drop it into New job.")
    if len(files) > MAX_MODEL_FILES:
        raise PrinterError(f"{title} has {len(files)} model files: download the ones you want from its page "
                           "and drop them into New job.")
    if sum(f["size"] for f in files) > MAX_BYTES:
        raise PrinterError("That model is over 200 MB; not downloading it.")
    names: list[str] = []
    try:
        for f in files:
            data = _graphql(client, "GetDownloadLink", LINK_QUERY, {"id": f["id"], "modelId": model_id,
                                                                    "fileType": "stl", "source": "model_detail"})
            link = (data.get("getDownloadLink") or {}) if isinstance(data, dict) else {}
            target = (link.get("output") or {}).get("link") if isinstance(link.get("output"), dict) else None
            if not link.get("ok") or not isinstance(target, str):
                errors = link.get("errors") if isinstance(link.get("errors"), list) else []
                why = "; ".join(str(m) for e in errors if isinstance(e, dict) for m in e.get("messages") or []) or "no link"
                raise PrinterError(f"Printables won't give {f['name']}: {why}.")
            # a file download only: a link that is itself a model page is not looked up again
            names += [n for n in _download(target, folder, client, budget) if n not in names]
    except PrinterError:
        for path in budget.written:              # all or nothing: take back what this page already wrote
            path.unlink(missing_ok=True)
        raise
    return names


def fetch(url: str, folder: Path, client=None, makerworld=None) -> list[str]:
    """Download a model (or a zip of models) and return the model file names now in `folder`. A
    Printables model page works too. A MakerWorld page goes to `makerworld(url, folder, client,
    budget)` (the owner's signed-in download); without one it is explained."""
    folder.mkdir(parents=True, exist_ok=True)
    own = client is None
    client = client or httpx.Client(follow_redirects=False, timeout=60,
                                    headers={"User-Agent": "printer-control/1.0"})
    try:
        if MAKERWORLD.match(url):
            if makerworld is None:
                raise PrinterError(MAKERWORLD_MESSAGE)
            return makerworld(url, folder, client, _Budget(MAX_BYTES))
        page = PRINTABLES.match(url)
        budget = _Budget(MAX_BYTES)
        if page:
            check_public(url)
            return _printables(page.group(1), folder, client, budget)
        return _download(url, folder, client, budget)
    except httpx.HTTPError as e:
        raise PrinterError(f"Download failed: {e}.") from e
    finally:
        if own:
            client.close()


def _download(url: str, folder: Path, client, budget: "_Budget") -> list[str]:
    for _ in range(MAX_REDIRECTS + 1):
        check_public(url)  # every hop: a public page may redirect somewhere private
        with client.stream("GET", url) as response:
            if response.is_redirect:
                url = urllib.parse.urljoin(url, response.headers["location"])
                continue
            if response.status_code != 200:
                raise PrinterError(f"The site answered {response.status_code} for that link.")
            name = name_from(url, response.headers.get("content-disposition", ""))
            if not name.lower().endswith((*MODEL_TYPES, ".zip")):
                raise PrinterError(
                    f"That link isn't a model file ({name}). Give the direct download link "
                    f"to a {', '.join(MODEL_TYPES)} or .zip file, not the model's web page.")
            target = folder / name
            try:
                with target.open("wb") as out:
                    for chunk in response.iter_bytes():
                        budget.spend(len(chunk))
                        out.write(chunk)
            except PrinterError:
                target.unlink(missing_ok=True)
                raise
            budget.written.append(target)
            return unzip(target, folder, budget) if name.lower().endswith(".zip") else [name]
    raise PrinterError("That link redirects too many times.")


def unzip(archive: Path, folder: Path, budget: "_Budget | None" = None) -> list[str]:
    """Pull only the model files out of a zip, flat, under safe names."""
    budget = budget or _Budget(MAX_BYTES)
    names = []
    try:
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                if info.is_dir() or not info.filename.lower().endswith(MODEL_TYPES):
                    continue
                if info.file_size > budget.remaining:
                    raise PrinterError("That zip unpacks to over 200 MB; stopped.")
                data = z.read(info)
                budget.spend(len(data))
                name = safe_name(info.filename)
                (folder / name).write_bytes(data)
                budget.written.append(folder / name)
                names.append(name)
    except zipfile.BadZipFile as e:
        raise PrinterError("That zip file is damaged.") from e
    finally:
        archive.unlink(missing_ok=True)
    if not names:
        raise PrinterError("That zip has no model files in it.")
    return names
