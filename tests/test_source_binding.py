"""Source responses cannot silently retarget the capture request."""
import unittest

from recorder.source import SourceClient, SourceConfig


class SourceBinding(unittest.TestCase):
    def setUp(self):
        self.client = SourceClient(SourceConfig("https://fixture.invalid/graphql", "https://fixture.invalid"),
                                   transport=lambda *_: (200, self.payload),
                                   get_transport=lambda *_: (200, self.payload))

    def test_rest_does_not_mix_another_episode_with_our_boundaries(self):
        episode = {"id": 18286, "started_at": "2026-12-09T08:00:00Z", "live_streamings": [
            {"streaming_type": "main", "streaming_url": "https://fixture.invalid/ours"}]}
        self.payload = {"neighbor": {"id": 18287, "live_streamings": [
            {"streaming_type": "main", "streaming_url": "https://fixture.invalid/other"}]}, "episode": episode}
        stream = self.client.resolve_live(18286)
        self.assertEqual(stream.url, "https://fixture.invalid/ours")
        self.assertEqual(stream.started_at, episode["started_at"])
        with self.assertRaisesRegex(RuntimeError, "UNBOUND_EPISODE"):
            self.client.resolve_live(18289)
        with self.assertRaisesRegex(RuntimeError, "STREAM_TARGET_NOT_FOUND"):
            self.client.resolve_live(18286, "different-camera")

    def test_graphql_binds_id_mode_and_camera_before_selecting(self):
        self.payload = {"data": {"node": {"id": "episode-A", "liveStreamings": [
            {"streamingType": "main", "streamingUrl": "https://fixture.invalid/live"}], "archiveStreamings": [
            {"streamingType": "second", "streamingUrl": "https://fixture.invalid/second"},
            {"streamingType": "main", "streamingUrl": "https://fixture.invalid/vod"}]}}}
        self.assertEqual(self.client.resolve_archive("episode-A").url, "https://fixture.invalid/vod")
        self.assertEqual(self.client.resolve_episode("episode-A", "live").url, "https://fixture.invalid/live")
        self.assertEqual(self.client.resolve_archive("episode-A", "second").url, "https://fixture.invalid/second")
        with self.assertRaisesRegex(RuntimeError, "UNBOUND_EPISODE"):
            self.client.resolve_archive("episode-B")
        with self.assertRaisesRegex(RuntimeError, "STREAM_TARGET_NOT_FOUND"):
            self.client.resolve_archive("episode-A", "unavailable")

    def test_rest_name_only_camera_field_is_recognized(self):
        # Sample shape from REST /live_episodes/{id}: live_streamings entries have
        # max_height/max_width/name/streaming_url/variants, with no streamingType.
        episode = {"id": 18300, "live_streamings": [
            {"name": "main", "max_width": 1920, "max_height": 1080,
             "streaming_url": "https://fixture.invalid/main", "variants": []},
            {"name": "studio-view", "max_width": 1920, "max_height": 1080,
             "streaming_url": "https://fixture.invalid/studio", "variants": []}]}
        self.payload = {"episode": episode}
        self.assertEqual(self.client.resolve_live(18300).url, "https://fixture.invalid/main")
        self.assertEqual(self.client.resolve_live(18300, "studio-view").url, "https://fixture.invalid/studio")
        with self.assertRaisesRegex(RuntimeError, "STREAM_TARGET_NOT_FOUND"):
            self.client.resolve_live(18300, "unavailable")
