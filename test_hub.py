import unittest
from unittest.mock import AsyncMock, patch, MagicMock
import asyncio
import io
import time
import json
import httpx
from PIL import Image
from fastapi.testclient import TestClient

from image_utils import process_image_to_webp, compute_image_hash
from state_manager import HubStateManager, DEFAULT_CLIENT
from spotify import SpotifyClient, SpotifyPollError
from main import app, state_mgr


class TestImageUtils(unittest.TestCase):
    def test_image_resizing_and_webp(self):
        # Create a test 100x100 RGB image
        img = Image.new("RGB", (100, 100), color=(255, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        raw_bytes = buf.getvalue()

        webp_bytes = process_image_to_webp(raw_bytes)
        self.assertIsNotNone(webp_bytes)

        # Verify output is a valid 64x64 WebP image
        out_img = Image.open(io.BytesIO(webp_bytes))
        self.assertEqual(out_img.size, (64, 64))
        self.assertEqual(out_img.format, "WEBP")

    def test_non_square_image_is_center_cropped(self):
        # 128x64: red 32px side bands around a green 64x64 center
        img = Image.new("RGB", (128, 64), color=(255, 0, 0))
        img.paste((0, 255, 0), (32, 0, 96, 64))
        buf = io.BytesIO()
        img.save(buf, format="PNG")

        out_img = Image.open(io.BytesIO(process_image_to_webp(buf.getvalue())))
        self.assertEqual(out_img.size, (64, 64))
        self.assertEqual(out_img.getpixel((0, 32))[:3], (0, 255, 0))
        self.assertEqual(out_img.getpixel((63, 32))[:3], (0, 255, 0))

    def test_image_hash_consistency(self):
        data1 = b"test_image_data_123"
        data2 = b"test_image_data_123"
        data3 = b"different_data"
        self.assertEqual(compute_image_hash(data1), compute_image_hash(data2))
        self.assertNotEqual(compute_image_hash(data1), compute_image_hash(data3))


class TestTuneshinePush(unittest.IsolatedAsyncioTestCase):
    """Exercises _push_to_tuneshine against a mocked device HTTP client."""

    async def asyncSetUp(self):
        self.mgr = HubStateManager("192.168.1.100")
        self.webp = process_image_to_webp(self._png((10, 20, 30)))

    async def asyncTearDown(self):
        await self.mgr.close()

    @staticmethod
    def _png(color):
        buf = io.BytesIO()
        Image.new("RGB", (50, 50), color=color).save(buf, format="PNG")
        return buf.getvalue()

    def _mock_post(self, *status_codes):
        responses = [MagicMock(status_code=code, text="") for code in status_codes]
        return patch.object(self.mgr._http, "post", new=AsyncMock(side_effect=responses))

    def _mock_device_source(self, image_source="local"):
        resp = MagicMock(status_code=200, text="")
        resp.json.return_value = {"imageSource": image_source}
        return patch.object(self.mgr._http, "get", new=AsyncMock(return_value=resp))

    async def test_new_artwork_uploads_multipart_with_track_name(self):
        meta = {"trackName": "Song 1", "artistName": "Artist", "albumName": "Album", "heartbeat": True}
        with self._mock_post(200) as post:
            await self.mgr._push_to_tuneshine(self.webp, meta)

        post.assert_awaited_once()
        files = post.await_args.kwargs["files"]
        self.assertEqual(files["image"], ("cover.webp", self.webp, "image/webp"))
        sent = json.loads(files["metadata"][1])
        self.assertEqual(sent, {"trackName": "Song 1", "artistName": "Artist", "albumName": "Album", "showDuringSleep": False})

    async def test_same_artwork_new_track_sends_metadata_only(self):
        with self._mock_post(200, 200) as post, self._mock_device_source("local"):
            await self.mgr._push_to_tuneshine(self.webp, {"trackName": "Song 1", "albumName": "Album"})
            await self.mgr._push_to_tuneshine(self.webp, {"trackName": "Song 2", "albumName": "Album"})

        self.assertEqual(post.await_count, 2)
        second = post.await_args_list[1].kwargs
        self.assertNotIn("files", second)
        self.assertEqual(second["json"], {"trackName": "Song 2", "albumName": "Album"})
        self.assertEqual(self.mgr.last_pushed_metadata["trackName"], "Song 2")

    async def test_same_artwork_same_metadata_is_skipped(self):
        meta = {"trackName": "Song 1", "albumName": "Album"}
        with self._mock_post(200) as post:
            await self.mgr._push_to_tuneshine(self.webp, meta)
            await self.mgr._push_to_tuneshine(self.webp, {**meta, "heartbeat": True})

        post.assert_awaited_once()

    async def test_metadata_only_409_falls_back_to_full_upload(self):
        with self._mock_post(200, 409, 200) as post, self._mock_device_source("local"):
            await self.mgr._push_to_tuneshine(self.webp, {"trackName": "Song 1"})
            await self.mgr._push_to_tuneshine(self.webp, {"trackName": "Song 2"})

        self.assertEqual(post.await_count, 3)
        self.assertIn("files", post.await_args_list[2].kwargs)
        self.assertEqual(self.mgr.last_pushed_metadata, {"trackName": "Song 2"})

    async def test_same_artwork_reuploads_when_device_shows_cloud_image(self):
        with self._mock_post(200, 200) as post, self._mock_device_source("remote"):
            await self.mgr._push_to_tuneshine(self.webp, {"trackName": "Song 1"})
            await self.mgr._push_to_tuneshine(self.webp, {"trackName": "Song 2"})

        self.assertEqual(post.await_count, 2)
        files = post.await_args_list[1].kwargs["files"]
        self.assertEqual(json.loads(files["metadata"][1]), {"trackName": "Song 2", "showDuringSleep": False})

    async def test_same_artwork_reuploads_when_device_state_is_unreadable(self):
        with self._mock_post(200, 200) as post, patch.object(self.mgr._http, "get", new=AsyncMock(side_effect=httpx.ConnectError("down"))):
            await self.mgr._push_to_tuneshine(self.webp, {"trackName": "Song 1"})
            await self.mgr._push_to_tuneshine(self.webp, {"trackName": "Song 2"})

        self.assertIn("files", post.await_args_list[1].kwargs)

    async def test_clear_resets_metadata_cache(self):
        with self._mock_post(200):
            await self.mgr._push_to_tuneshine(self.webp, {"trackName": "Song 1"})
        with patch.object(self.mgr._http, "delete", new=AsyncMock(return_value=MagicMock(status_code=200))):
            await self.mgr._clear_tuneshine()
        self.assertIsNone(self.mgr.last_uploaded_hash)
        self.assertIsNone(self.mgr.last_pushed_metadata)


class TestDeviceRetry(unittest.IsolatedAsyncioTestCase):
    """The device misses updates while it is unreachable and must catch up afterwards."""

    async def asyncSetUp(self):
        delay = patch("state_manager.RETRY_SECONDS", 0.05)
        delay.start()
        self.addCleanup(delay.stop)
        self.mgr = HubStateManager("192.168.1.100", clear_delay=0.0)
        self.ok = MagicMock(status_code=200, text="")
        self.down = httpx.ConnectError("down")

    async def asyncTearDown(self):
        await self.mgr.close()

    @staticmethod
    def _png(color=(1, 2, 3)):
        buf = io.BytesIO()
        Image.new("RGB", (50, 50), color=color).save(buf, format="PNG")
        return buf.getvalue()

    def _device(self, method, *results):
        return patch.object(self.mgr._http, method, new=AsyncMock(side_effect=list(results)))

    async def _settled(self):
        for _ in range(200):
            await asyncio.sleep(0.01)
            if self.mgr._retry_task is None:
                return
        self.fail("the device never caught up")

    async def test_failed_upload_is_retried_for_the_same_spotify_track(self):
        with self._device("post", self.down, MagicMock(status_code=503, text=""), self.ok) as post:
            await self.mgr.on_spotify_playing("sp1", self._png(), {"trackName": "Song"})
            await self._settled()
        self.assertEqual(post.await_count, 3)
        self.assertEqual(self.mgr.last_pushed_metadata, {"trackName": "Song"})

    async def test_failed_clear_is_retried(self):
        with self._device("post", self.ok), self._device("delete", self.down, self.ok) as delete:
            await self.mgr.on_external_playing(self._png(), {"trackName": "Song"})
            await self.mgr.on_external_stopped()
            await self._settled()
        self.assertEqual(delete.await_count, 2)
        self.assertIsNone(self.mgr.last_uploaded_hash)

    async def test_retry_sends_what_plays_now(self):
        with self._device("post", self.ok, self.ok) as post, self._device("delete", self.down) as delete:
            await self.mgr.on_external_playing(self._png(), {"trackName": "Old"})
            await self.mgr.on_external_stopped()
            await self.mgr.on_external_playing(self._png(), {"trackName": "New"})
            await asyncio.sleep(0.2)
        delete.assert_awaited_once()
        self.assertEqual(post.await_count, 2)
        # The clear may have reached the device, so the same cover is uploaded in full again
        self.assertIn("files", post.await_args.kwargs)

    async def test_retry_waits_longer_while_the_device_stays_away(self):
        self.mgr._retry_delay = 200.0
        with self._device("post", self.down, self.ok):
            await self.mgr.on_external_playing(self._png(), {"trackName": "One"})
            self.assertEqual(self.mgr._retry_delay, 300.0)
            await self.mgr.on_external_playing(self._png(), {"trackName": "Two"})
        self.assertEqual(self.mgr._retry_delay, 0.05)
        self.assertIsNone(self.mgr._retry_task)


class TestPerClientSlots(unittest.IsolatedAsyncioTestCase):
    """Each external client (Windows, Navidrome, Plex) has its own playback slot."""

    async def asyncSetUp(self):
        self.mgr = HubStateManager("192.168.1.100", clear_delay=0.0)
        self.mgr._push_to_tuneshine = AsyncMock()
        self.mgr._clear_tuneshine = AsyncMock()
        buf = io.BytesIO()
        Image.new("RGB", (50, 50), color=(9, 9, 9)).save(buf, format="PNG")
        self.img = buf.getvalue()

    async def asyncTearDown(self):
        await self.mgr.close()

    async def test_stop_from_other_client_keeps_display(self):
        await self.mgr.on_external_playing(self.img, {"trackName": "Phone"}, client="plex")
        await self.mgr.on_external_playing(self.img, {"trackName": "PC"}, client="windows")
        self.assertEqual(self.mgr.active_client, "windows")

        # Plexamp pausing on the phone must not clear the PC's display
        await self.mgr.on_external_stopped(client="plex")
        self.assertEqual(self.mgr.active_client, "windows")
        self.mgr._clear_tuneshine.assert_not_called()

    async def test_owner_stop_falls_back_to_other_playing_client(self):
        await self.mgr.on_external_playing(self.img, {"trackName": "Phone"}, client="plex")
        await self.mgr.on_external_playing(self.img, {"trackName": "PC"}, client="windows")

        await self.mgr.on_external_stopped(client="windows")
        self.assertEqual(self.mgr.active_source, "external")
        self.assertEqual(self.mgr.active_client, "plex")
        self.assertEqual(self.mgr._push_to_tuneshine.await_args.args[1], {"trackName": "Phone"})
        self.mgr._clear_tuneshine.assert_not_called()

        await self.mgr.on_external_stopped(client="plex")
        self.assertIsNone(self.mgr.active_source)
        self.mgr._clear_tuneshine.assert_awaited_once()

    async def test_heartbeat_is_per_client(self):
        await self.mgr.on_external_playing(self.img, {"trackName": "PC", "heartbeat": True}, client="windows")
        self.assertTrue(await self.mgr.on_heartbeat("windows"))
        self.assertFalse(await self.mgr.on_heartbeat("navidrome"))

    async def test_unknown_client_stop_is_ignored(self):
        await self.mgr.on_external_playing(self.img, {"trackName": "PC"}, client="windows")
        await self.mgr.on_external_stopped(client="navidrome")
        self.assertEqual(self.mgr.active_client, "windows")
        self.mgr._clear_tuneshine.assert_not_called()

    async def test_held_spotify_event_keeps_owner_pending_clear(self):
        mgr = HubStateManager("192.168.1.100", clear_delay=0.05)
        mgr._push_to_tuneshine = AsyncMock()
        mgr._clear_tuneshine = AsyncMock()
        await mgr.on_external_playing(self.img, {"trackName": "Phone"}, client="plex")
        await mgr.on_external_playing(self.img, {"trackName": "PC"}, client="windows")

        # Windows stops, then Spotify changes track while Plex still plays
        await mgr.on_external_stopped(client="windows")
        await mgr.on_spotify_playing("sp1", self.img, {"trackName": "Held"})
        await asyncio.sleep(0.3)

        # The pending stop still resolved to Plex instead of leaving Windows' art up
        self.assertEqual(mgr.active_client, "plex")
        self.assertEqual(mgr._push_to_tuneshine.await_args.args[1], {"trackName": "Phone"})
        await mgr.close()

    async def test_undecodable_image_keeps_owner_pending_clear(self):
        mgr = HubStateManager("192.168.1.100", clear_delay=0.05)
        mgr._push_to_tuneshine = AsyncMock()
        mgr._clear_tuneshine = AsyncMock()
        await mgr.on_external_playing(self.img, {"trackName": "PC"}, client="windows")
        await mgr.on_external_stopped(client="windows")

        await mgr.on_external_playing(b"not an image", {"trackName": "Broken"}, client="navidrome")
        await asyncio.sleep(0.3)

        self.assertNotIn("navidrome", mgr.clients)
        self.assertIsNone(mgr.active_source)
        mgr._clear_tuneshine.assert_awaited_once()
        await mgr.close()

    async def test_client_table_is_bounded(self):
        for i in range(20):
            await self.mgr.on_external_playing(self.img, {"trackName": str(i)}, client=f"c{i}")
            await self.mgr.on_external_stopped(client=f"c{i}")
        self.assertLessEqual(len(self.mgr.clients), 8)


class TestStateManager(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mgr = HubStateManager("192.168.1.100", clear_delay=0.0)
        self.mgr._push_to_tuneshine = AsyncMock()
        self.mgr._clear_tuneshine = AsyncMock()

    async def asyncTearDown(self):
        await self.mgr.close()

    async def test_external_priority_over_spotify(self):
        img = Image.new("RGB", (50, 50), color=(255, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        dummy_img = buf.getvalue()
        meta1 = {"artistName": "Artist 1", "albumName": "Album 1", "serviceName": "Navidrome"}
        meta2 = {"artistName": "Artist 2", "albumName": "Album 2", "serviceName": "Spotify"}

        # 1. Navidrome starts playing
        await self.mgr.on_external_playing(dummy_img, meta1)
        self.assertEqual(self.mgr.active_source, "external")
        self.assertTrue(self.mgr.clients[DEFAULT_CLIENT]["is_playing"])

        # 2. Spotify starts playing -> held as fallback, no upload
        await self.mgr.on_spotify_playing("spot1", dummy_img, meta2)
        self.assertEqual(self.mgr.active_source, "external")
        self.assertTrue(self.mgr.spotify_state["is_playing"])
        self.mgr._push_to_tuneshine.assert_awaited_once()

        # 3. Spotify stops -> Navidrome keeps the display
        await self.mgr.on_spotify_stopped()
        self.assertEqual(self.mgr.active_source, "external")
        self.assertTrue(self.mgr.clients[DEFAULT_CLIENT]["is_playing"])

        # 4. Navidrome stops -> Display clears to idle
        await self.mgr.on_external_stopped()
        self.assertIsNone(self.mgr.active_source)
        self.assertFalse(self.mgr.clients[DEFAULT_CLIENT]["is_playing"])
        self.mgr._clear_tuneshine.assert_called()

    async def test_spotify_fallback_and_external_takeover(self):
        img = Image.new("RGB", (50, 50), color=(0, 0, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        dummy_img = buf.getvalue()
        spotify_meta = {"trackName": "Phone Song", "serviceName": "Spotify"}

        # Spotify alone owns the display
        await self.mgr.on_spotify_playing("spot1", dummy_img, spotify_meta)
        self.assertEqual(self.mgr.active_source, "spotify")

        # An external client starting takes over
        await self.mgr.on_external_playing(dummy_img, {"trackName": "PC Song", "serviceName": "Windows"})
        self.assertEqual(self.mgr.active_source, "external")

        # External stopping falls back to Spotify's track
        await self.mgr.on_external_stopped()
        self.assertEqual(self.mgr.active_source, "spotify")
        self.assertEqual(self.mgr._push_to_tuneshine.await_args.args[1], spotify_meta)
        self.mgr._clear_tuneshine.assert_not_called()

    async def test_debounced_clear_cancellation(self):
        # Test that rapid DELETE -> POST cancels the pending clear and avoids blank screen
        mgr = HubStateManager("192.168.1.100", clear_delay=0.1)
        mgr._push_to_tuneshine = AsyncMock()
        mgr._clear_tuneshine = AsyncMock()

        img = Image.new("RGB", (50, 50), color=(0, 255, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        dummy_img = buf.getvalue()
        meta1 = {"artistName": "Artist 1", "albumName": "Album 1", "serviceName": "Navidrome"}
        meta2 = {"artistName": "Artist 2", "albumName": "Album 2", "serviceName": "Navidrome"}

        # 1. Initial track playing
        await mgr.on_external_playing(dummy_img, meta1)
        self.assertEqual(mgr.active_source, "external")

        # 2. External stopped event arrives (e.g. Navidrome websocket disconnect or track change)
        await mgr.on_external_stopped()
        self.assertIsNotNone(mgr._pending_clear_task)

        # 3. Next track arrives immediately (within debounce window)
        await asyncio.sleep(0.02)
        await mgr.on_external_playing(dummy_img, meta2)

        # 4. Wait out the original debounce period
        await asyncio.sleep(0.15)

        # Clear should NEVER have been called on the physical device
        mgr._clear_tuneshine.assert_not_called()
        self.assertEqual(mgr.active_source, "external")
        await mgr.close()

    async def test_debounced_clear_execution(self):
        # Test that clear executes after debounce duration when no new track arrives
        mgr = HubStateManager("192.168.1.100", clear_delay=0.05)
        mgr._push_to_tuneshine = AsyncMock()
        mgr._clear_tuneshine = AsyncMock()

        img = Image.new("RGB", (50, 50), color=(0, 0, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        dummy_img = buf.getvalue()
        meta = {"artistName": "Artist 1", "albumName": "Album 1", "serviceName": "Navidrome"}

        await mgr.on_external_playing(dummy_img, meta)
        await mgr.on_external_stopped()

        # Before delay completes, display has not cleared
        self.assertFalse(mgr.clients[DEFAULT_CLIENT]["is_playing"])
        mgr._clear_tuneshine.assert_not_called()

        # After delay completes, clear is executed
        await asyncio.sleep(0.3)
        mgr._clear_tuneshine.assert_called_once()
        self.assertIsNone(mgr.active_source)
        await mgr.close()

    async def test_heartbeat_watchdog_timeout(self):
        # Test that missing heartbeats trigger display clear after watchdog timeout
        mgr = HubStateManager("192.168.1.100", clear_delay=0.0, heartbeat_timeout=0.05)
        mgr._push_to_tuneshine = AsyncMock()
        cleared = []

        async def clear_like_http():
            await asyncio.sleep(0)
            cleared.append(True)

        mgr._clear_tuneshine = clear_like_http

        img = Image.new("RGB", (50, 50), color=(100, 100, 100))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        dummy_img = buf.getvalue()
        meta = {"artistName": "Artist 1", "albumName": "Album 1", "serviceName": "Windows", "heartbeat": True}

        # 1. Start playback with heartbeat enabled
        await mgr.on_external_playing(dummy_img, meta)
        self.assertEqual(mgr.active_source, "external")
        self.assertTrue(mgr.clients[DEFAULT_CLIENT]["is_playing"])
        self.assertIn(DEFAULT_CLIENT, mgr._watchdogs)

        # 2. Wait out the watchdog timeout
        await asyncio.sleep(0.3)

        # 3. Watchdog should have triggered clear
        self.assertFalse(mgr.clients[DEFAULT_CLIENT]["is_playing"])
        self.assertIsNone(mgr.active_source)
        self.assertEqual(cleared, [True])
        await mgr.close()

    async def test_heartbeat_reset_prevents_timeout(self):
        # Test that periodic heartbeats keep the session alive
        mgr = HubStateManager("192.168.1.100", clear_delay=0.0, heartbeat_timeout=0.06)
        mgr._push_to_tuneshine = AsyncMock()
        mgr._clear_tuneshine = AsyncMock()

        img = Image.new("RGB", (50, 50), color=(100, 100, 100))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        dummy_img = buf.getvalue()
        meta = {"artistName": "Artist 1", "albumName": "Album 1", "serviceName": "Windows", "heartbeat": True}

        await mgr.on_external_playing(dummy_img, meta)

        # Send heartbeats every 0.03s (before 0.06s timeout)
        for _ in range(3):
            await asyncio.sleep(0.03)
            refreshed = await mgr.on_heartbeat()
            self.assertTrue(refreshed)

        # Still playing
        self.assertTrue(mgr.clients[DEFAULT_CLIENT]["is_playing"])
        self.assertEqual(mgr.active_source, "external")
        mgr._clear_tuneshine.assert_not_called()
        await mgr.close()

    async def test_heartbeat_cancelled_on_stop(self):
        mgr = HubStateManager("192.168.1.100", clear_delay=0.0, heartbeat_timeout=0.05)
        mgr._push_to_tuneshine = AsyncMock()
        mgr._clear_tuneshine = AsyncMock()

        img = Image.new("RGB", (50, 50), color=(100, 100, 100))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        dummy_img = buf.getvalue()
        meta = {"artistName": "Artist 1", "albumName": "Album 1", "serviceName": "Windows", "heartbeat": True}

        await mgr.on_external_playing(dummy_img, meta)
        self.assertIn(DEFAULT_CLIENT, mgr._watchdogs)

        # External stopped
        await mgr.on_external_stopped()
        self.assertNotIn(DEFAULT_CLIENT, mgr._watchdogs)

        # on_heartbeat should now return False when not playing
        refreshed = await mgr.on_heartbeat()
        self.assertFalse(refreshed)
        await mgr.close()

    async def test_client_without_heartbeat_times_out(self):
        # A client that sends no heartbeats (Plex, Navidrome) and never reports a stop is released after idle_timeout
        mgr = HubStateManager("192.168.1.100", clear_delay=0.0, heartbeat_timeout=30.0, idle_timeout=0.05)
        mgr._push_to_tuneshine = AsyncMock()
        mgr._clear_tuneshine = AsyncMock()

        buf = io.BytesIO()
        Image.new("RGB", (50, 50), color=(100, 100, 100)).save(buf, format="PNG")
        meta = {"artistName": None, "albumName": "Album 1", "serviceName": "Plexamp"}

        await mgr.on_external_playing(buf.getvalue(), meta, client="plex")
        self.assertTrue(mgr.clients["plex"]["is_playing"])
        self.assertEqual(mgr.clients["plex"]["track_id"], "Album 1")

        await asyncio.sleep(0.3)
        self.assertFalse(mgr.clients["plex"]["is_playing"])
        self.assertIsNone(mgr.active_source)
        mgr._clear_tuneshine.assert_called_once()
        await mgr.close()

    async def test_heartbeat_timeout_while_spotify_active(self):
        mgr = HubStateManager("192.168.1.100", clear_delay=0.0, heartbeat_timeout=0.05)
        mgr._push_to_tuneshine = AsyncMock()
        mgr._clear_tuneshine = AsyncMock()

        img = Image.new("RGB", (50, 50), color=(100, 100, 100))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        dummy_img = buf.getvalue()
        meta = {"artistName": "Artist 1", "albumName": "Album 1", "serviceName": "Windows", "heartbeat": True}

        await mgr.on_external_playing(dummy_img, meta)
        await mgr.on_spotify_playing("spot1", dummy_img, {"serviceName": "Spotify"})
        self.assertTrue(await mgr.on_heartbeat())

        # Watchdog marks the silent client stopped without touching Spotify's display
        await asyncio.sleep(0.3)
        self.assertFalse(mgr.clients[DEFAULT_CLIENT]["is_playing"])
        self.assertEqual(mgr.active_source, "spotify")
        mgr._clear_tuneshine.assert_not_called()

        # Spotify stopping must not fall back to the stale external artwork
        await mgr.on_spotify_stopped()
        self.assertIsNone(mgr.active_source)
        mgr._clear_tuneshine.assert_called_once()
        await mgr.close()

    async def test_spotify_repeat_poll_keeps_external_display(self):
        img = Image.new("RGB", (50, 50), color=(100, 100, 100))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        dummy_img = buf.getvalue()

        await self.mgr.on_spotify_playing("spot1", dummy_img, {"serviceName": "Spotify"})
        await self.mgr.on_external_playing(dummy_img, {"serviceName": "Navidrome"})
        self.assertEqual(self.mgr.active_source, "external")

        await self.mgr.on_spotify_playing("spot1", dummy_img, {"serviceName": "Spotify"})
        self.assertEqual(self.mgr.active_source, "external")

        # A new Spotify track is still only held as fallback while the external client plays
        await self.mgr.on_spotify_playing("spot2", dummy_img, {"serviceName": "Spotify"})
        self.assertEqual(self.mgr.active_source, "external")
        self.assertEqual(self.mgr.spotify_state["track_id"], "spot2")


class TestSpotifyClient(unittest.IsolatedAsyncioTestCase):
    async def test_spotify_rate_limit_backoff(self):
        client = SpotifyClient("id", "secret", "token")
        client._access_token = "valid_token"
        client._token_expires_at = time.time() + 3600

        # Simulate 429 response with Retry-After header
        mock_response = MagicMock()
        mock_response.status_code = 429
        mock_response.headers = {"Retry-After": "15"}

        with patch.object(client._http, "get", new=AsyncMock(return_value=mock_response)):
            with self.assertRaises(SpotifyPollError):
                await client.get_currently_playing()
            self.assertTrue(client.is_rate_limited)
            self.assertGreater(client.rate_limit_remaining, 10.0)

        # Subsequent call should fail fast without a network request
        with patch.object(client._http, "get", new=AsyncMock()) as mock_get:
            with self.assertRaises(SpotifyPollError):
                await client.get_currently_playing()
            mock_get.assert_not_called()

    async def test_rejected_refresh_token_is_logged_once_and_not_retried_every_poll(self):
        client = SpotifyClient("id", "secret", "revoked")
        rejected = MagicMock(status_code=400, text='{"error":"invalid_grant"}')

        with patch.object(client._http, "post", new=AsyncMock(return_value=rejected)) as mock_post:
            with self.assertLogs("tuneshine-hub.spotify", level="ERROR") as logs:
                self.assertIsNone(await client.get_access_token())
            self.assertEqual(len(logs.output), 1)
            self.assertEqual(mock_post.await_count, 1)

            # Polling again inside the cooldown neither asks Spotify nor logs again
            for _ in range(3):
                self.assertIsNone(await client.get_access_token())
            self.assertEqual(mock_post.await_count, 1)
            with self.assertRaises(SpotifyPollError):
                await client.get_currently_playing()

            # Once the cooldown is over it asks again, without repeating the error message
            client._auth_retry_at = 0
            self.assertIsNone(await client.get_access_token())
            self.assertEqual(mock_post.await_count, 2)

        accepted = MagicMock(status_code=200)
        accepted.json.return_value = {"access_token": "new", "expires_in": 3600}
        client._auth_retry_at = 0
        with patch.object(client._http, "post", new=AsyncMock(return_value=accepted)):
            self.assertEqual(await client.get_access_token(), "new")
        self.assertFalse(client._auth_failure_logged)
        await client.close()

    async def test_poll_errors_are_not_reported_as_stopped(self):
        client = SpotifyClient("id", "secret", "token")
        client._access_token = "valid_token"
        client._token_expires_at = time.time() + 3600

        for failure in (MagicMock(status_code=500), MagicMock(status_code=503), httpx.ConnectTimeout("timeout")):
            mock_get = AsyncMock(side_effect=failure) if isinstance(failure, Exception) else AsyncMock(return_value=failure)
            with patch.object(client._http, "get", new=mock_get):
                with self.assertRaises(SpotifyPollError):
                    await client.get_currently_playing()

        # 204 (nothing playing) and a paused player are real stops
        with patch.object(client._http, "get", new=AsyncMock(return_value=MagicMock(status_code=204))):
            self.assertIsNone(await client.get_currently_playing())
        paused = MagicMock(status_code=200)
        paused.json.return_value = {"is_playing": False, "item": {"id": "x"}}
        with patch.object(client._http, "get", new=AsyncMock(return_value=paused)):
            self.assertIsNone(await client.get_currently_playing())
        await client.close()


class TestSpotifyPollingWorker(unittest.IsolatedAsyncioTestCase):
    async def test_persistent_poll_failure_is_treated_as_stop(self):
        import main

        clock = [1000.0]
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += 20.0
            if len(sleeps) >= 6:
                raise asyncio.CancelledError

        stopped = AsyncMock()
        with patch.object(main.settings, "spotify_enabled", True), \
             patch.object(main.SpotifyClient, "is_configured", new=True), \
             patch.object(main.spotify_client, "get_currently_playing", new=AsyncMock(side_effect=SpotifyPollError("down"))), \
             patch.object(main.state_mgr, "on_spotify_stopped", new=stopped), \
             patch.object(main.time, "time", side_effect=lambda: clock[0]), \
             patch.object(main.asyncio, "sleep", new=fake_sleep):
            with self.assertRaises(asyncio.CancelledError):
                await main.spotify_polling_worker()

        # Short failures keep state; once past SPOTIFY_FAILURE_STOP_AFTER it stops exactly once
        stopped.assert_awaited_once()


class TestFastAPIEndpoints(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        state_mgr._push_to_tuneshine = AsyncMock()
        state_mgr._clear_tuneshine = AsyncMock()

    def test_health_endpoint(self):
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["version"], app.version)

    def test_state_endpoint(self):
        resp = self.client.get("/state")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("active_source", data)
        self.assertIn("external_playing", data)
        self.assertIn("spotify_playing", data)

    def test_oversized_request_body_is_refused_before_it_is_parsed(self):
        from main import MAX_REQUEST_BYTES

        too_big = b"\0" * (MAX_REQUEST_BYTES + 1)

        # Declared length is checked immediately
        resp = self.client.post("/image", files={"image": ("cover.jpg", too_big, "image/jpeg")})
        self.assertEqual(resp.status_code, 413)

        # A body streamed without a length is cut off while it arrives
        def chunks():
            for start in range(0, len(too_big), 1024 * 1024):
                yield too_big[start:start + 1024 * 1024]

        resp = self.client.post(
            "/image",
            content=chunks(),
            headers={"Content-Type": "multipart/form-data; boundary=x"},
        )
        self.assertEqual(resp.status_code, 413)

    def test_post_image_accepts_metadata_that_is_not_an_object(self):
        buf = io.BytesIO()
        Image.new("RGB", (50, 50), color=(255, 255, 0)).save(buf, format="JPEG")
        for metadata in ("[]", "5", '"text"', '{"artistName": null, "albumName": null}'):
            resp = self.client.post(
                "/image",
                files={"image": ("cover.jpg", buf.getvalue(), "image/jpeg")},
                data={"metadata": metadata},
            )
            self.assertEqual(resp.status_code, 200, metadata)
        self.client.delete("/image")

    def test_post_image_refuses_an_unreadable_image(self):
        resp = self.client.post("/image", files={"image": ("cover.png", b"not an image", "image/png")})
        self.assertEqual(resp.status_code, 400)

    def test_post_image_and_delete_endpoints(self):
        img = Image.new("RGB", (50, 50), color=(255, 255, 0))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        raw_jpeg = buf.getvalue()

        meta = {"artistName": "Test Artist", "albumName": "Test Album", "serviceName": "Navidrome"}

        # POST /image
        resp = self.client.post(
            "/image",
            files={"image": ("cover.jpg", raw_jpeg, "image/jpeg")},
            data={"metadata": json.dumps(meta)},
        )
        self.assertEqual(resp.status_code, 200)

        # Verify state
        state_resp = self.client.get("/state")
        self.assertEqual(state_resp.json()["active_source"], "external")

        # DELETE /image
        del_resp = self.client.delete("/image")
        self.assertEqual(del_resp.status_code, 200)

    def test_heartbeat_endpoint(self):
        # 1. Heartbeat when nothing playing -> returns ignored
        resp = self.client.post("/heartbeat")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "ignored")

        # 2. Start playing
        img = Image.new("RGB", (50, 50), color=(255, 255, 0))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        raw_jpeg = buf.getvalue()
        meta = {"artistName": "Artist", "albumName": "Album", "serviceName": "Windows", "heartbeat": True}

        self.client.post(
            "/image",
            files={"image": ("cover.jpg", raw_jpeg, "image/jpeg")},
            data={"metadata": json.dumps(meta)},
        )

        # 3. Heartbeat via POST /heartbeat -> returns ok
        hb_resp = self.client.post("/heartbeat")
        self.assertEqual(hb_resp.status_code, 200)
        self.assertEqual(hb_resp.json()["status"], "ok")

        # 4. Heartbeat via PUT /image alias -> returns ok
        put_resp = self.client.put("/image")
        self.assertEqual(put_resp.status_code, 200)
        self.assertEqual(put_resp.json()["status"], "ok")

        # Clean up
        self.client.delete("/image")


class TestPlexWebhook(unittest.TestCase):
    def setUp(self):
        from config import settings

        self.original_plex_filters = (
            settings.plex_allowed_users,
            settings.plex_allowed_libraries,
            settings.plex_allowed_players,
            settings.plex_servicename,
        )
        settings.plex_allowed_users = ""
        settings.plex_allowed_libraries = ""
        settings.plex_allowed_players = ""
        settings.plex_servicename = "Plexamp"
        state_mgr._push_to_tuneshine = AsyncMock()
        state_mgr._clear_tuneshine = AsyncMock()
        self.client = TestClient(app)

    def tearDown(self):
        from config import settings

        (
            settings.plex_allowed_users,
            settings.plex_allowed_libraries,
            settings.plex_allowed_players,
            settings.plex_servicename,
        ) = self.original_plex_filters

    def _create_sample_image(self) -> bytes:
        img = Image.new("RGB", (64, 64), color=(0, 128, 255))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        return buf.getvalue()

    def test_plex_webhook_play_with_attached_thumb(self):
        raw_img = self._create_sample_image()
        payload = {
            "event": "media.play",
            "Account": {"title": "user", "id": 1},
            "Player": {"title": "Plexamp"},
            "Metadata": {
                "type": "track",
                "librarySectionTitle": "Music",
                "librarySectionID": 2,
                "title": "Track Title",
                "parentTitle": "Album Title",
                "grandparentTitle": "Artist Name",
                "ratingKey": "9999",
            },
        }

        resp = self.client.post(
            "/webhook/plex",
            data={"payload": json.dumps(payload)},
            files={"thumb": ("thumb.jpg", raw_img, "image/jpeg")},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "playing")
        self.assertEqual(data["metadata"]["artistName"], "Artist Name")
        self.assertEqual(data["metadata"]["albumName"], "Album Title")
        self.assertEqual(data["metadata"]["trackName"], "Track Title")
        self.assertEqual(data["metadata"]["serviceName"], "Plexamp")

    def test_plex_webhook_stop(self):
        payload = {
            "event": "media.stop",
            "Account": {"title": "user"},
            "Player": {"title": "Plexamp"},
            "Metadata": {
                "type": "track",
                "title": "Track Title",
            },
        }

        resp = self.client.post(
            "/webhook/plex",
            data={"payload": json.dumps(payload)},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "stopped")

    def test_plex_webhook_filters_non_music(self):
        raw_img = self._create_sample_image()
        # Episode/Movie payload
        payload = {
            "event": "media.play",
            "Account": {"title": "user"},
            "Player": {"title": "Plex for Apple TV"},
            "Metadata": {
                "type": "episode",
                "title": "Episode 1",
                "parentTitle": "Season 1",
                "grandparentTitle": "Show Name",
            },
        }

        resp = self.client.post(
            "/webhook/plex",
            data={"payload": json.dumps(payload)},
            files={"thumb": ("thumb.jpg", raw_img, "image/jpeg")},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "ignored")
        self.assertIn("non-music", resp.json()["reason"])

    def test_plex_webhook_null_media_type(self):
        payload = {"event": "media.play", "Metadata": {"type": None, "librarySectionType": None}}

        resp = self.client.post("/webhook/plex", data={"payload": json.dumps(payload)})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "ignored")

    def test_plex_webhook_user_filter(self):
        from config import settings
        orig_users = settings.plex_allowed_users
        try:
            settings.plex_allowed_users = "user,admin"
            raw_img = self._create_sample_image()

            # Allowed user
            payload_ok = {
                "event": "media.play",
                "Account": {"title": "user"},
                "Metadata": {"type": "track", "title": "Song"},
            }
            resp_ok = self.client.post(
                "/webhook/plex",
                data={"payload": json.dumps(payload_ok)},
                files={"thumb": ("thumb.jpg", raw_img, "image/jpeg")},
            )
            self.assertEqual(resp_ok.json()["status"], "playing")

            # Disallowed user
            payload_bad = {
                "event": "media.play",
                "Account": {"title": "guest_user"},
                "Metadata": {"type": "track", "title": "Song"},
            }
            resp_bad = self.client.post(
                "/webhook/plex",
                data={"payload": json.dumps(payload_bad)},
                files={"thumb": ("thumb.jpg", raw_img, "image/jpeg")},
            )
            self.assertEqual(resp_bad.json()["status"], "ignored")
            self.assertIn("not in allowed users", resp_bad.json()["reason"])
        finally:
            settings.plex_allowed_users = orig_users

    def test_plex_webhook_library_filter(self):
        from config import settings
        orig_libs = settings.plex_allowed_libraries
        try:
            settings.plex_allowed_libraries = "Music,Lossless,4"
            raw_img = self._create_sample_image()

            # Allowed library title
            payload_ok = {
                "event": "media.play",
                "Account": {"title": "user"},
                "Metadata": {"type": "track", "librarySectionTitle": "Music", "title": "Song"},
            }
            resp_ok = self.client.post(
                "/webhook/plex",
                data={"payload": json.dumps(payload_ok)},
                files={"thumb": ("thumb.jpg", raw_img, "image/jpeg")},
            )
            self.assertEqual(resp_ok.json()["status"], "playing")

            # Allowed library ID
            payload_id_ok = {
                "event": "media.play",
                "Account": {"title": "user"},
                "Metadata": {"type": "track", "librarySectionID": 4, "title": "Song"},
            }
            resp_id_ok = self.client.post(
                "/webhook/plex",
                data={"payload": json.dumps(payload_id_ok)},
                files={"thumb": ("thumb.jpg", raw_img, "image/jpeg")},
            )
            self.assertEqual(resp_id_ok.json()["status"], "playing")

            # Disallowed library
            payload_bad = {
                "event": "media.play",
                "Account": {"title": "user"},
                "Metadata": {"type": "track", "librarySectionTitle": "Audiobooks", "librarySectionID": 9, "title": "Song"},
            }
            resp_bad = self.client.post(
                "/webhook/plex",
                data={"payload": json.dumps(payload_bad)},
                files={"thumb": ("thumb.jpg", raw_img, "image/jpeg")},
            )
            self.assertEqual(resp_bad.json()["status"], "ignored")
            self.assertIn("not in allowed libraries", resp_bad.json()["reason"])
        finally:
            settings.plex_allowed_libraries = orig_libs

    def test_plex_webhook_player_filter(self):
        from config import settings
        orig_players = settings.plex_allowed_players
        try:
            settings.plex_allowed_players = "Plexamp"
            raw_img = self._create_sample_image()

            # Allowed player
            payload_ok = {
                "event": "media.play",
                "Player": {"title": "Plexamp"},
                "Metadata": {"type": "track", "title": "Song"},
            }
            resp_ok = self.client.post(
                "/webhook/plex",
                data={"payload": json.dumps(payload_ok)},
                files={"thumb": ("thumb.jpg", raw_img, "image/jpeg")},
            )
            self.assertEqual(resp_ok.json()["status"], "playing")

            # Disallowed player
            payload_bad = {
                "event": "media.play",
                "Player": {"title": "Plex Web"},
                "Metadata": {"type": "track", "title": "Song"},
            }
            resp_bad = self.client.post(
                "/webhook/plex",
                data={"payload": json.dumps(payload_bad)},
                files={"thumb": ("thumb.jpg", raw_img, "image/jpeg")},
            )
            self.assertEqual(resp_bad.json()["status"], "ignored")
            self.assertIn("not in allowed players", resp_bad.json()["reason"])
        finally:
            settings.plex_allowed_players = orig_players

    def test_plex_webhook_remote_artwork_fetch(self):
        from main import plex_handler
        raw_img = self._create_sample_image()

        with patch.object(plex_handler, "fetch_remote_artwork", new=AsyncMock(return_value=raw_img)):
            payload = {
                "event": "media.play",
                "Metadata": {
                    "type": "track",
                    "title": "Remote Song",
                    "parentTitle": "Remote Album",
                    "grandparentTitle": "Remote Artist",
                    "thumb": "/library/metadata/12345/thumb/12345",
                },
            }

            resp = self.client.post(
                "/webhook/plex",
                data={"payload": json.dumps(payload)},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["status"], "playing")
            self.assertEqual(resp.json()["metadata"]["artistName"], "Remote Artist")


class TestUntrustedInput(unittest.IsolatedAsyncioTestCase):
    async def test_remote_artwork_only_requests_artwork_paths(self):
        from plex import PlexWebhookHandler
        from config import Settings

        handler = PlexWebhookHandler(Settings(plex_url="http://plex.test:32400", plex_token="token"))
        try:
            handler._http.get = AsyncMock(return_value=MagicMock(status_code=200, content=b"art"))
            for path in ("/library/sections/all/refresh", "/library/metadata/1/thumb/2/../../../refresh", "@evil.test/x", "/library/metadata/1/thumb/2?x=1"):
                self.assertIsNone(await handler.fetch_remote_artwork(path))
            handler._http.get.assert_not_called()

            self.assertEqual(await handler.fetch_remote_artwork("/library/metadata/12/thumb/1699999999"), b"art")
            handler._http.get.assert_called_once_with(
                "http://plex.test:32400/library/metadata/12/thumb/1699999999", headers={"X-Plex-Token": "token"}
            )
        finally:
            await handler.close()

    def test_oversized_upload_is_rejected(self):
        from main import MAX_UPLOAD_BYTES

        client = TestClient(app)
        resp = client.post("/image", files={"image": ("big.jpg", b"\0" * (MAX_UPLOAD_BYTES + 1), "image/jpeg")})
        self.assertEqual(resp.status_code, 413)

    def test_huge_dimensions_are_rejected_before_decoding(self):
        from image_utils import process_image_to_webp

        buf = io.BytesIO()
        Image.new("1", (8000, 8000)).save(buf, format="PNG")
        with self.assertRaises(ValueError):
            process_image_to_webp(buf.getvalue())


if __name__ == "__main__":
    unittest.main()


