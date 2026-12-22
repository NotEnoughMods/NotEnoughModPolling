import asyncio
import contextvars
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from plugins import nemp


async def run_cycles(poller, cycles, get, troubled, after_cycle=None):
    plugin = nemp.Plugin()
    plugin.poller = poller
    plugin.troubled_mods = troubled.copy()
    poller.config = {"irc": {"staff_channel": "#staff"}}
    poller.session = MagicMock()
    poller.session.get.side_effect = lambda url, **kwargs: get(plugin.poll_cycle_count, url)
    poller._host_delay = 0
    poller.build_html = MagicMock()
    router = AsyncMock()
    handle = SimpleNamespace(base={"plugin": plugin, "router": router, "channels": [], "poll_time": 1800})
    snapshots = []

    async def end_cycle(_delay):
        snapshots.append(plugin.troubled_mods.copy())
        if after_cycle:
            after_cycle(len(snapshots))
        if len(snapshots) == cycles:
            raise asyncio.CancelledError

    with patch.object(nemp, "asyncio", wraps=asyncio) as clock, pytest.raises(asyncio.CancelledError):
        clock.sleep = end_cycle
        await nemp.polling_task(handle, None)
    return plugin, snapshots, [call.args[1] for call in router.send_message.await_args_list]


def response(status=200):
    request = MagicMock()
    result = MagicMock(status=status, headers={})
    request.__aenter__.return_value = result
    result.text = AsyncMock(return_value="missing")
    result.json = AsyncMock(return_value={"files": []})
    if status >= 500:
        result.raise_for_status.side_effect = aiohttp.ClientResponseError(MagicMock(), (), status=status)
    return request


def cf_mod(index):
    return {"active": True, "parser": "cfwidget", "curse": {"id": str(index)}}


class TestPollingOutage:
    @pytest.mark.parametrize(
        "failure",
        [TimeoutError, aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, 503, 429],
    )
    async def test_outage_and_recovery(self, mod_poller, failure):
        mod_poller.mods = {str(i): cf_mod(i) for i in range(128)}
        mod_poller.mods["other"] = {"active": True, "parser": "other"}
        requests = Counter()

        async def other(_mod):
            await mod_poller.fetch_json("https://other.example/files")
            return {}

        mod_poller.check_other = other

        def get(cycle, url):
            if "other.example" in url:
                requests["other"] += 1
                return response()
            requests[cycle] += 1
            if cycle == 3:
                return response()
            if isinstance(failure, int):
                return response(failure)
            raise failure

        prior = {"0": 2, "127": 1}
        plugin, snapshots, messages = await run_cycles(mod_poller, 4, get, prior)
        attempts = 3 if failure == 429 else 1
        assert requests == {0: 5 * attempts, 1: 1, 2: 1, 3: 128, "other": 4}
        assert snapshots == [prior, prior, prior, {}]
        assert not plugin.auto_disabled_mods
        assert len(messages) == 2
        assert "api.cfwidget.com appears unavailable" in messages[0] and "128 mods" in messages[0]
        assert "api.cfwidget.com is responding again" in messages[1]

    async def test_isolated_failures_and_missing_mod(self, mod_poller):
        mod_poller.mods = {str(i): cf_mod(i) for i in range(4)}

        def get(_cycle, url):
            if url.endswith("/0"):
                raise TimeoutError
            if url.endswith("/1"):
                return response(404)
            if url.endswith("/2"):
                return response(429)
            return response(200)

        plugin, snapshots, messages = await run_cycles(mod_poller, 3, get, {})
        assert snapshots == [{"0": 1, "2": 1}, {"0": 2, "2": 2}, {}]
        assert set(plugin.auto_disabled_mods) == {"0", "1", "2"}
        assert "HTTP 404" in messages[0]
        assert mod_poller.mods["3"]["active"]

    async def test_streak_resets_after_success(self, mod_poller):
        mod_poller.mods = {str(i): cf_mod(i) for i in range(9)}
        requests = 0
        succeeded = None

        def get(_cycle, url):
            nonlocal requests, succeeded
            requests += 1
            if requests == 5:
                succeeded = url.rsplit("/", 1)[-1]
                return response(200)
            raise TimeoutError

        plugin, snapshots, messages = await run_cycles(mod_poller, 1, get, {})
        assert requests == 9
        assert succeeded is not None
        assert not messages
        assert not plugin.auto_disabled_mods
        assert snapshots == [{str(i): 1 for i in range(9) if str(i) != succeeded}]

    async def test_manual_check_does_not_affect_active_cycle(self, mod_poller):
        mod_poller.mods = {str(i): cf_mod(i) for i in range(4)}
        mod_poller.mods["manual"] = cf_mod(999)
        mod_poller.mods["manual"]["active"] = False
        manual_ran = False

        def get(_cycle, _url):
            raise TimeoutError

        original_check = mod_poller.check_mod

        async def check_with_manual(mod, simulation=False):
            nonlocal manual_ran
            result = await original_check(mod, simulation=simulation)
            if not simulation and not manual_ran:
                manual_ran = True
                # Run manual check in a fresh context (like !nemp test from an IRC command).
                await asyncio.get_running_loop().create_task(
                    original_check("manual", simulation=True),
                    context=contextvars.Context(),
                )
            return result

        with patch.object(mod_poller, "check_mod", side_effect=check_with_manual):
            plugin, snapshots, messages = await run_cycles(mod_poller, 1, get, {})

        assert manual_ran
        assert not messages
        assert not plugin.auto_disabled_mods
        assert snapshots == [{str(i): 1 for i in range(4)}]

    async def test_outage_count_updates_across_cycles(self, mod_poller):
        mod_poller.mods = {str(i): cf_mod(i) for i in range(6)}

        def get(cycle, _url):
            if cycle == 2:
                return response(200)
            raise TimeoutError

        def after_cycle(completed):
            if completed == 1:
                mod_poller.mods["5"]["active"] = False

        plugin, _snapshots, messages = await run_cycles(mod_poller, 3, get, {}, after_cycle=after_cycle)
        assert not plugin.auto_disabled_mods
        assert "6 mods" in messages[0]
        assert "5 mods" in messages[1]

    async def test_outage_pruned_when_all_host_mods_disabled(self, mod_poller):
        mod_poller.mods = {str(i): cf_mod(i) for i in range(6)}

        def get(cycle, url):
            if cycle == 2 and url.endswith("/1"):
                return response(200)
            raise TimeoutError

        def after_cycle(completed):
            if completed == 1:
                for info in mod_poller.mods.values():
                    info["active"] = False
            elif completed == 2:
                mod_poller.mods["0"]["active"] = True
                mod_poller.mods["1"]["active"] = True

        plugin, snapshots, messages = await run_cycles(mod_poller, 3, get, {}, after_cycle=after_cycle)
        assert len(messages) == 1
        assert "appears unavailable" in messages[0]
        assert snapshots[-1] == {"0": 1}
        assert not plugin.auto_disabled_mods
