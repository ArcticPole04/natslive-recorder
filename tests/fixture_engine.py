"""Controlled 0.6.0-style metadata and numbered fixture segments. No network."""
from pathlib import Path
import json
import sys
import time


def main():
    behavior, fixture = sys.argv[1], Path(sys.argv[2])
    if behavior in ("empty", "stop", "stalled"):
        if behavior == "stalled":
            Path("capture.ts").write_bytes((fixture / "s0.ts").read_bytes())
        if behavior != "empty":
            time.sleep(50)
        return 0
    if behavior == "one_then_empty" and Path.cwd().name != "a000":
        return 0
    folder = Path("tmp") / "capture"
    track = folder / "0____"
    track.mkdir(parents=True)
    urls = [line for line in Path("frozen.m3u8").read_text(encoding="utf-8").splitlines()
            if line.startswith("http://127.0.0.1:")]
    assert len(urls) == 3
    segments = []
    with Path("capture.ts").open("xb") as output:
        for index, url in enumerate(urls):
            data = (fixture / f"s{index}.ts").read_bytes()
            output.write(data)
            if behavior != "short" or index != 1:
                (track / f"{index}.ts").write_bytes(data if behavior != "wrong_bytes" else b"different")
            segments.append(dict(Index=index, Url=url, Duration=2, IsEncrypted=False))
    if behavior == "reordered":
        segments[1]["Url"], segments[2]["Url"] = segments[2]["Url"], segments[1]["Url"]
    if behavior != "missing_meta":
        (folder / "meta_selected.json").write_text(json.dumps([{
            "SegmentsCount": 3, "Playlist": {"IsLive": False, "MediaParts": [{"MediaSegments": segments}]}
        }]))
    return 7 if behavior in ("nonzero", "one_then_empty") else 0


if __name__ == "__main__":
    raise SystemExit(main())
