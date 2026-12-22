import asyncio
import contextlib
import json
import logging
import re
import urllib.parse
from contextvars import ContextVar
from datetime import UTC, datetime
from xml.etree import ElementTree

import aiohttp
import yaml
from aiohttp.helpers import parse_http_date
from jinja2 import Environment, FileSystemLoader, select_autoescape

logger = logging.getLogger("mod_polling.poller")


class NEMPException(Exception):
    pass


class InvalidVersion(NEMPException):
    def __str__(self):
        return repr(self.args[0])


MAX_FETCH_ATTEMPTS = 3
RETRY_AFTER_FALLBACK_CAP = 60.0
HOST_FAILURE_LIMIT = 5
_current_cycle = ContextVar("poll_cycle", default=None)


class RateLimited(Exception):
    pass


class _HostSuspended(Exception):
    pass


class PollCycle:
    """Track only scheduled requests, not concurrent manual checks or startup traffic."""

    def __init__(self, outages):
        self.outages = outages
        self.streaks = {}
        self.blocked = set()
        self.suspended = {}
        self.recovered = {}

    def activate(self):
        return _current_cycle.set(self)

    @contextlib.contextmanager
    def request(self, host):
        if host in self.blocked:
            error = _HostSuspended(host)
            self.suspended[error] = host
            raise error

        try:
            yield
        except (TimeoutError, aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, RateLimited) as error:
            self._failure(host, error)
            raise
        except aiohttp.ClientResponseError as error:
            if 500 <= error.status < 600:
                self._failure(host, error)
            else:
                self._reachable(host)
            raise
        except NEMPException, ValueError:
            # A mod-specific HTTP error or invalid JSON still proves reachability.
            self._reachable(host)
            raise
        else:
            self._reachable(host)

    def _reachable(self, host):
        self.streaks.pop(host, None)
        if host in self.outages:
            self.recovered[host] = self.outages.pop(host)

    def _failure(self, host, error):
        streak = self.streaks.setdefault(host, [])
        streak.append(error)
        if host in self.outages or len(streak) >= HOST_FAILURE_LIMIT:
            self.blocked.add(host)
            self.suspended.update(dict.fromkeys(streak, host))


def _retry_after_seconds(value: str | None) -> float | None:
    """Parse a Retry-After header value (RFC 9110 §10.2.3) into a non-negative
    seconds delta, or ``None`` if missing/unparseable.

    Accepts delta-seconds or HTTP-date in any of the three forms allowed by
    §5.6.7 (IMF-fixdate, RFC 850, or asctime).
    """
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    dt = parse_http_date(value)
    if dt is None:
        return None
    return max(0.0, (dt - datetime.now(UTC)).total_seconds())


class ModPoller:
    def __init__(self):
        self.nem_versions = []
        self.mods = {}
        self.invalid_versions = []
        self.session = None
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._host_delay: float = 0.5

        self.jinja_env = Environment(
            loader=FileSystemLoader("mod_polling"),
            autoescape=select_autoescape(["html"]),
        )

        self.load_config()
        self.load_version_blocklist()
        self.load_mc_mapping()
        self.build_mod_dict()

    async def fetch_page(self, url, timeout=10, decode_json=False, ratelimit=True, **kwargs):
        host = urllib.parse.urlparse(url).hostname
        if host not in self._host_locks:
            self._host_locks[host] = asyncio.Lock()

        lock = self._host_locks[host] if ratelimit else contextlib.nullcontext()

        async with lock:
            cycle = _current_cycle.get()
            max_attempts = 1 if cycle and host in cycle.outages else MAX_FETCH_ATTEMPTS
            with cycle.request(host) if cycle else contextlib.nullcontext():
                return await self._fetch_locked(url, host, timeout, decode_json, ratelimit, max_attempts, kwargs)

    async def _fetch_locked(self, url, host, timeout, decode_json, ratelimit, max_attempts, kwargs):
        for attempt in range(max_attempts):
            delay = None
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=timeout), **kwargs) as response:
                if response.status == 429:
                    if attempt == max_attempts - 1:
                        if max_attempts == 1:
                            logger.warning("Got HTTP 429 for %s; giving up", url)
                        else:
                            logger.warning(
                                "Got HTTP 429 for %s and exhausted %d attempts; giving up",
                                url,
                                max_attempts,
                            )
                        raise RateLimited(f"HTTP 429 for {url}")
                    delay = _retry_after_seconds(response.headers.get("Retry-After"))
                    if delay is None:
                        delay = min(self._host_delay * (2**attempt), RETRY_AFTER_FALLBACK_CAP)
                    logger.info(
                        "Got HTTP 429 for %s; sleeping %.1fs before retry (attempt %d/%d)",
                        url,
                        delay,
                        attempt + 1,
                        max_attempts,
                    )
                elif 400 <= response.status < 500:
                    if response.status == 404 and host == "api.cfwidget.com":
                        body = await response.text()
                        logger.warning(
                            "CFWidget returned HTTP 404 for %s: %s",
                            url,
                            json.dumps({"headers": dict(response.headers), "body": body}),
                        )
                    raise NEMPException(f"HTTP {response.status} for {url}")
                else:
                    response.raise_for_status()

                    if decode_json:
                        result = await response.json(content_type=None)
                    else:
                        result = await response.text()

                    if ratelimit:
                        await asyncio.sleep(self._host_delay)
                    return result

            # Outside response context (socket returned to pool); only
            # reached via the 429 branch above, which always sets `delay`.
            await asyncio.sleep(delay)

    async def fetch_json(self, *args, **kwargs):
        return await self.fetch_page(*args, decode_json=True, **kwargs)

    def load_config(self):
        try:
            with open("mod_polling/config.yml") as f:
                self.config = yaml.safe_load(f)
        except:
            logger.error("You need to setup the mod_polling/config.yml file")
            raise

        self._host_delay = self.config.get("polling", {}).get("host_delay", 0.5)

    def load_version_blocklist(self):
        try:
            with open("mod_polling/version_blocklist.yml") as f:
                self.invalid_versions = yaml.safe_load(f)
        except:
            logger.error("You need to setup the mod_polling/version_blocklist.yml file")
            raise

        # compile regexes for performance
        self.invalid_versions = [re.compile(regex, re.IGNORECASE) for regex in self.invalid_versions[:]]

    async def load_mc_blocklist(self):
        with open("mod_polling/mc_blocklist.yml") as f:
            self.mc_blocklist = yaml.safe_load(f)  # type: list[str]

        # Load additional versions from the Mojang version manifest
        # It's ok if this happens to fail
        try:
            async with self.session.get("https://launchermeta.mojang.com/mc/game/version_manifest.json") as response:
                r = await response.json(content_type=None)

            # Add anything that isn't a release to the blocklist
            additional = [version["id"] for version in r["versions"] if version["type"] != "release"]
            self.mc_blocklist.extend(additional)
        except Exception:
            logger.warning("Failed to load additional blocked MC versions from Mojang version manifest", exc_info=True)

        # Deduplicate versions
        self.mc_blocklist = set(self.mc_blocklist)

    def load_mc_mapping(self):
        with open("mod_polling/mc_mapping.yml") as f:
            self.mc_mapping = yaml.safe_load(f)

    def _find_regex(self, data):
        """
        Internal-use recursive function to find the regex for a mod's polling
        information data dict.
        The mod's data is passed as an argument so it can be re-used for other
        things which rely on a unique 'regex' key.
        """
        if isinstance(data, dict):
            if "regex" in data:
                return data["regex"]
            else:
                for v in data.values():
                    ret = self._find_regex(v)
                    if ret:
                        return ret
        else:
            # ignore other types
            return

    def compile_regex(self, mod):
        regex = self._find_regex(self.mods[mod])

        if regex:
            self.mods[mod]["_regex"] = re.compile(regex, re.IGNORECASE)

    def get_mod_regex(self, mod):
        return self.mods[mod].get("_regex")

    def match_mod_regex(self, mod, data):
        return self.mods[mod]["_regex"].search(data)

    def build_mod_dict(self):
        with open("mod_polling/mods.json", "rb") as modList:
            self.mods = json.load(modList)

        for mod in self.mods:
            self.compile_regex(mod)

            self.mods[mod]["nem_versions"] = {}

    def build_html(self):
        self.jinja_env.get_template("index.jinja2").stream(mods=self.mods).dump("mod_polling/htdocs/index.html")

    async def query_nem(self):
        self.nem_versions = await self.fetch_json("https://bot.notenoughmods.com/?json")

    async def init_nem_versions(self):
        our_mods = {}

        for json_mod_name, json_info in self.mods.items():
            # The NEM mod name is set in 'name', defaults to json_mod_name
            # We then convert it to lowercase so we can make a case-insensitive comparison
            nem_mod_name = json_info.get("name", json_mod_name).lower()

            our_mods.setdefault(nem_mod_name, []).append(json_mod_name)

        # for MC version in NEM's list
        for nem_list_name in self.nem_versions:
            # Resolve mapped MC versions (e.g. 1.4.6 -> 1.4.7) so data is
            # stored under the canonical name used by get/set_nem_version.
            storage_key = self.mc_mapping.get(nem_list_name, nem_list_name)

            # Get the NEM List for this MC Version
            nem_list = await self.fetch_json(
                "https://bot.notenoughmods.com/" + nem_list_name + ".json", ratelimit=False
            )

            # For each NEM Mod...
            for nem_mod in nem_list:
                # Possible NEM name for the mod are the name itself and its aliases
                nem_mod_names = [nem_mod["name"]] + nem_mod["aliases"]

                for nem_mod_name in nem_mod_names:
                    # This is a map of NEM mod name -> internal (mods.json) mod name
                    our_names = our_mods.get(nem_mod_name.lower())

                    # Is it in our mods.json?
                    if our_names:
                        # Grab the dev and release version
                        for our_name in our_names:
                            self.mods[our_name]["nem_versions"][storage_key] = {
                                "dev": nem_mod.get("dev", ""),
                                "version": nem_mod.get("version", ""),
                            }

    async def check_jenkins(self, mod):
        jsonres = await self.fetch_json(
            self.mods[mod]["jenkins"]["url"] + "?tree=changeSet[items[msg]],artifacts[fileName]"
        )
        filename = jsonres["artifacts"][self.mods[mod]["jenkins"]["item"]]["fileName"]
        match = self.match_mod_regex(mod, filename)
        output = match.groupdict()
        with contextlib.suppress(BaseException):
            output["change"] = jsonres["changeSet"]["items"][0]["msg"]
        return output

    async def check_mcforge_v2(self, mod):
        jsonres = await self.fetch_json(self.mods[mod]["mcforge"]["url"])

        if self.mods[mod]["mcforge"].get("slim", False):
            result = {}

            for promo_name, version in jsonres["promos"].items():
                match = re.match(
                    r"^(?P<mc>[0-9]+(?:\.[0-9]+)+)-(?P<type>latest|recommended)$",
                    promo_name,
                )

                if not match:
                    continue

                mc_version = match.group("mc")
                promo_type = match.group("type")

                field = "version" if promo_type == "recommended" else "dev"

                result.setdefault(mc_version, {})[field] = version

            return result
        else:
            for promo in jsonres["promos"]:
                if promo == self.mods[mod]["mcforge"]["promo"]:
                    return {
                        self.mods[mod]["mcforge"]["promoType"]: jsonres["promos"][promo]["version"],
                        "mc": jsonres["promos"][promo]["mcversion"],
                    }

            return {}

    async def check_forge_json(self, mod):
        jsonres = await self.fetch_json(self.mods[mod]["forgejson"]["url"])

        if "promos" not in jsonres:
            return {}

        versions = {}

        for promo, version in jsonres["promos"].items():
            if promo == "reserved":
                # thanks Hea3veN
                continue

            mc, promo_type = promo.split("-", 1)

            version_type = "dev" if promo_type == "latest" else "version"

            versions.setdefault(mc, {})[version_type] = version

        # Finishing touches
        for mc, version_info in versions.items():
            if "dev" in version_info and "version" in version_info and version_info["dev"] == version_info["version"]:
                del versions[mc]["dev"]

        return versions

    async def check_html(self, mod):
        page = await self.fetch_page(self.mods[mod]["html"]["url"])

        reverse = self.mods[mod]["html"].get("reverse", False)
        version_type = self.mods[mod]["html"].get("version_type", "version")
        regex = self.get_mod_regex(mod)

        versions = {}

        for match in regex.finditer(page):
            mc_version = match.group("mc")
            mod_version = match.group("version")

            if mc_version not in versions or reverse:
                versions[mc_version] = mod_version

        result = {}

        for mc_version, mod_version in versions.items():
            result[mc_version] = {version_type: mod_version}

        return result

    async def check_sponge_maven(self, mod):
        page = await self.fetch_page(self.mods[mod]["sponge_maven"]["url"])
        metadata = ElementTree.fromstring(page)
        versions = {}

        for version_element in metadata.findall("./versioning/versions/version"):
            coordinate = version_element.text
            components = coordinate.split("-", 2) if coordinate else []

            if len(components) != 3 or not all(components):
                raise NEMPException(f"Unexpected SpongeForge version: {coordinate!r}")

            mc_version, _forge_version, sponge_version = components
            version_type = "dev" if "-" in sponge_version else "version"
            versions.setdefault(mc_version, {})[version_type] = sponge_version

        return versions

    async def check_cfwidget(self, mod):
        # Field name from the JSON to be used against the regex (name or display, name by default)
        field_name = self.mods[mod]["curse"].get("field", "name")

        jsonres = await self.fetch_json("https://api.cfwidget.com/" + self.mods[mod]["curse"]["id"])

        if jsonres.get("accepted"):
            # CFWidget doesn't have the information and queued up an update
            return {}
        elif "error" in jsonres:
            raise NEMPException("cfwidget: " + jsonres.get("error"))

        # Sometimes CFWidget returns no files, but the issue resolves itself after a while,
        # so we just temporarily return an empty result
        if not jsonres["files"]:
            return {}

        sorted_files = sorted(jsonres["files"], key=lambda x: x["id"], reverse=True)
        latest_release_id = sorted_files[0]["id"]
        versions = {}
        mc_version_regex = re.compile(r"^[0-9]+(?:\.[0-9]+)+$")

        for release in sorted_files:
            mc_versions = [version for version in release["versions"] if mc_version_regex.match(version)]
            if not mc_versions:
                continue

            match = self.match_mod_regex(mod, release[field_name])
            if not match:
                if release["id"] == latest_release_id:
                    raise NEMPException(
                        "Regex is outdated (doesn't match against latest release). Latest: "
                        + release[field_name]
                        + ", Regex: "
                        + self.get_mod_regex(mod).pattern
                    )

                # If this release isn't the latest one, we just assume it's an old one and skip it
                continue

            version_type = "version" if release["type"].lower() == "release" else "dev"
            mod_version = match.groupdict()["version"]

            for mc_version in mc_versions:
                versions.setdefault(mc_version, {}).setdefault(version_type, mod_version)

        return versions

    async def check_github_release(self, mod):
        repo = self.mods[mod]["github"].get("repo")

        client_id = self.config.get("github", {}).get("client_id")
        client_secret = self.config.get("github", {}).get("client_secret")

        url = "https://api.github.com/repos/" + repo + "/releases"

        if client_id and client_secret:
            headers = {"Authorization": aiohttp.encode_basic_auth(client_id, client_secret)}
            releases = await self.fetch_json(url, headers=headers)
        else:
            releases = await self.fetch_json(url)

        type_ = self.mods[mod]["github"].get("type", "asset")

        if type_ == "asset":
            regex = self.get_mod_regex(mod)

            for release in releases:
                for asset in release["assets"]:
                    match = regex.search(asset["name"])
                    if match:
                        result = match.groupdict()
                        if release["prerelease"]:
                            result["dev"] = result["version"]
                            del result["version"]
                        return result
        elif type_ == "tag":
            release = releases[0]

            tag_name = release["tag_name"]

            if "regex" in self.mods[mod]["github"]:
                result = self.match_mod_regex(mod, tag_name).groupdict()

                if release["prerelease"]:
                    result["dev"] = result["version"]
                    del result["version"]

                return result
            else:
                if release["prerelease"]:
                    return {"dev": tag_name}
                else:
                    return {"version": tag_name}
        else:
            raise ValueError(f"Invalid type {type_!r} for check_github_release parser")

    async def check_buildcraft(self, mod):
        page = await self.fetch_page(
            "https://raw.githubusercontent.com/BuildCraft/BuildCraft/master/buildcraft_resources/versions.txt"
        )

        # filter empty lines
        lines = [line for line in page.splitlines() if line]

        mc, _mod_name, version = lines[-1].split(":")

        return {"mc": mc, "version": version}

    async def check_neoforge(self, mod):
        neoforge = self.mods[mod]["neoforge"]

        async def fetch_with_fallback(url, fallback_url):
            try:
                return await self.fetch_json(url)
            except Exception:
                if not fallback_url:
                    raise
                return await self.fetch_json(fallback_url)

        async def fetch_legacy():
            legacy_url = neoforge.get("legacy_url")
            if not legacy_url:
                return {}

            try:
                return await fetch_with_fallback(legacy_url, neoforge.get("legacy_fallback_url"))
            except Exception:
                logger.warning("Failed to fetch legacy NeoForge versions", exc_info=True)
                return {}

        jsonres, legacy_jsonres = await asyncio.gather(
            fetch_with_fallback(neoforge["url"], neoforge.get("fallback_url")),
            fetch_legacy(),
        )

        result = {}

        # Iterate newest first (API returns oldest first)
        for neoforge_version in reversed(jsonres.get("versions", [])):
            # Skip 0.x joke/test versions
            if neoforge_version.startswith("0"):
                continue

            # Skip alpha versions
            if "-alpha" in neoforge_version:
                continue

            # Skip snapshot builds (+ denotes MC snapshot identifier)
            if "+" in neoforge_version:
                continue

            mc_version = self._neoforge_mc_version(neoforge_version)
            is_beta = "-beta" in neoforge_version

            if mc_version not in result:
                result[mc_version] = {}

            mc_entry = result[mc_version]

            if is_beta:
                # Only store beta as dev if no same-or-newer stable exists
                if "dev" not in mc_entry and "version" not in mc_entry:
                    mc_entry["dev"] = neoforge_version
            elif "version" not in mc_entry:
                mc_entry["version"] = neoforge_version

        for coordinate in reversed(legacy_jsonres.get("versions", [])):
            match = re.fullmatch(
                r"(?P<mc>[0-9]+(?:\.[0-9]+)+)-(?P<version>[0-9]+(?:\.[0-9]+)+)",
                coordinate,
            )
            if not match:
                continue

            version_info = match.groupdict()
            result.setdefault(version_info["mc"], {}).setdefault("version", version_info["version"])

        return result

    @staticmethod
    def _neoforge_mc_version(neoforge_version):
        """Derive the Minecraft version from a NeoForge version string.

        <26: prepend "1." to first two parts (e.g. 21.1.222 -> 1.21.1)
        >=26: first three parts, drop trailing .0 (e.g. 26.1.1.0-beta -> 26.1.1)
        """
        base = neoforge_version.split("-")[0]
        parts = base.split(".")

        if int(parts[0]) >= 26:
            mc = parts[0] + "." + parts[1]
            if parts[2] != "0":
                mc += "." + parts[2]
            return mc
        else:
            return "1." + parts[0] + "." + parts[1]

    def is_version_valid(self, version):
        return all(not regex.search(version) for regex in self.invalid_versions)

    # Returns the version string with some replacements, like:
    # - whitespace (space/tab/etc) replaced by hyphen
    def clean_version(self, version):
        version = re.sub(r"\s+", "-", version)
        # remove any extra hyphens
        version = re.sub(r"-+", "-", version)
        return version

    # Trims additional ".0" at the end of the version until the
    # version has only 2 groups ("1.0")
    def clean_mc_version(self, version):
        while version.endswith(".0") and version.count(".") > 1:
            version = version[:-2]
        return version

    def get_nem_version(self, mod, nem_list):
        mapped_list = self.mc_mapping.get(nem_list)

        if mapped_list:
            nem_list = mapped_list

        version = self.mods[mod]["nem_versions"].get(nem_list, {}).get("version", "")

        if version == "dev-only":
            # dev-only means there's no release version, so we make that transparent to the parsers
            return ""
        else:
            return version

    def get_nem_dev_version(self, mod, nem_list):
        mapped_list = self.mc_mapping.get(nem_list)

        if mapped_list:
            nem_list = mapped_list

        return self.mods[mod]["nem_versions"].get(nem_list, {}).get("dev", "")

    def set_nem_version(self, mod, version, nem_list):
        mapped_list = self.mc_mapping.get(nem_list)

        if mapped_list:
            nem_list = mapped_list

        self.mods[mod]["nem_versions"].setdefault(nem_list, {})["version"] = version

    def set_nem_dev_version(self, mod, version, nem_list):
        mapped_list = self.mc_mapping.get(nem_list)

        if mapped_list:
            nem_list = mapped_list

        self.mods[mod]["nem_versions"].setdefault(nem_list, {})["dev"] = version

    def get_proper_name(self, mod):
        lower_mod = mod.lower()

        for mod_name in self.mods:
            if lower_mod == mod_name.lower():
                return mod_name

        return None

    async def check_mod(self, mod, simulation=False):
        try:
            output = await getattr(self, "check_" + self.mods[mod]["parser"])(mod)

            if output is None:
                raise NEMPException("Parser returned null")

            if isinstance(output, dict) and ("version" in output or "dev" in output):
                # legacy parser
                if "mc" not in output:
                    if "mc" in self.mods[mod]:
                        mc = self.mods[mod]["mc"]
                    else:
                        # if it doesn't return a Minecraft version and there's no default, we bail out
                        raise NEMPException("No Minecraft version was returned by the parser")
                else:
                    mc = output["mc"]

                # convert to new format
                new_output = {mc: {}}

                if "version" in output:
                    new_output[mc]["version"] = output["version"]

                if "dev" in output:
                    new_output[mc]["dev"] = output["dev"]

                if "change" in output:
                    new_output[mc]["changelog"] = output["change"]

                output = new_output

            statuses = []

            for mc, version_info in output.items():
                # [mc version, dev version, release version, changelog]
                status = [None, "", "", None]

                mc = self.clean_mc_version(mc)

                if mc in self.mc_mapping:
                    mc = self.mc_mapping[mc]

                if mc in self.mc_blocklist:
                    logger.debug("Skipping blocked MC version %s for %s, version_info=%r", mc, mod, version_info)
                    continue

                status[0] = mc

                local_dev = self.get_nem_dev_version(mod, mc)

                if "dev" in version_info:
                    # Remove whitespace at the end and start
                    remote_dev = self.clean_version(version_info["dev"].strip())

                    # validate version
                    if not remote_dev or not self.is_version_valid(remote_dev):
                        raise InvalidVersion(remote_dev)

                    if simulation or local_dev != remote_dev:
                        status[1] = remote_dev

                local_release = self.get_nem_version(mod, mc)

                if "version" in version_info:
                    # Remove whitespace at the end and start
                    remote_release = self.clean_version(version_info["version"].strip())

                    # validate version
                    if not remote_release or not self.is_version_valid(remote_release):
                        raise InvalidVersion(remote_release)

                    if simulation or local_release != remote_release:
                        status[2] = remote_release

                if "changelog" in version_info and "changelog" not in self.mods[mod]:
                    status[3] = version_info["changelog"]

                if simulation or (status[1] or status[2]):
                    statuses.append(status)

            return (statuses, None)
        except _HostSuspended as e:
            return ([], e)
        except Exception as e:
            logger.exception("%s failed to be polled", mod)
            return ([], e)  # an exception was raised, so we return a True


async def setup():
    nem = ModPoller()
    nem.session = aiohttp.ClientSession(
        headers={"User-agent": "NotEnoughMods:Polling/2.0 (+https://github.com/NotEnoughMods/NotEnoughModPolling)"},
    )
    await nem.load_mc_blocklist()
    await nem.query_nem()
    await nem.init_nem_versions()
    nem.build_html()
    return nem
