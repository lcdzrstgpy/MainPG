import hashlib
import io
from concurrent.futures import ThreadPoolExecutor

import pytest
from PIL import Image, ImageDraw

from wh_local.modules.product_processing.domain.product_visual_assets import ProductVisualAssetStore

_KEY = hashlib.sha256(b"original inputs").hexdigest()
_CHANGED_KEY = hashlib.sha256(b"changed inputs").hexdigest()
_COLOR = (46, 118, 193)


def _image_bytes(*, size=(48, 36), color=_COLOR, format="PNG"):
    with Image.new("RGB", size, color) as image:
        output = io.BytesIO()
        image.save(output, format=format)
        return output.getvalue()


def test_workspace_and_draft_are_isolated_and_fingerprint_changes_miss(tmp_path):
    store = ProductVisualAssetStore(tmp_path)
    assert store.get("draft", _KEY, "Shop/A") is None
    assert not list(tmp_path.iterdir())

    first = store.save("draft", _KEY, _image_bytes(), "Shop/A")
    assert store.get("draft", _KEY.upper(), "Shop/A") == first
    assert store.get("draft", _KEY, "Shop_A") is None  # Same cleaned workspace label.
    assert store.get("draft", _KEY, "shop/a") is None  # Case-insensitive filesystem.
    assert store.get("other-draft", _KEY, "Shop/A") is None
    assert store.get("draft", _CHANGED_KEY, "Shop/A") is None

    second = store.save("draft", _KEY, _image_bytes(color=(180, 90, 30)), "Shop_A")
    assert second != first
    assert store.get("draft", _KEY, "Shop_A") == second
    assert store.get("draft", _KEY, "Shop/A") == first


def test_save_center_crops_without_stretching_or_recoloring(tmp_path):
    source = Image.new("RGB", (300, 100), (180, 40, 20))
    ImageDraw.Draw(source).rectangle((100, 0, 199, 99), fill=_COLOR)
    output = io.BytesIO()
    source.save(output, format="PNG")

    store = ProductVisualAssetStore(tmp_path)
    normalized = store.save("draft", _KEY, output.getvalue(), "workspace")
    with Image.open(io.BytesIO(normalized)) as image:
        assert image.format == "JPEG"
        assert image.size == (1200, 1200)
        for point in [(30, 600), (600, 600), (1170, 600)]:
            assert image.getpixel(point) == pytest.approx(_COLOR, abs=2)
    assert ProductVisualAssetStore(tmp_path).get("draft", _KEY, "workspace") == normalized


@pytest.mark.parametrize("corruption", ["junk", "truncated", "wrong-size", "wrong-format"])
def test_bad_cached_data_misses_and_next_save_recovers(tmp_path, corruption):
    store = ProductVisualAssetStore(tmp_path)
    source = _image_bytes()
    normalized = store.save("draft", _KEY, source, "workspace")
    (cached_file,) = tmp_path.rglob("*.jpg")
    invalid_data = {
        "junk": b"not an image",
        "truncated": normalized[: len(normalized) // 2],
        "wrong-size": _image_bytes(format="JPEG"),
        "wrong-format": _image_bytes(size=(1200, 1200)),
    }
    cached_file.write_bytes(invalid_data[corruption])
    assert store.get("draft", _KEY, "workspace") is None
    assert store.save("draft", _KEY, source, "workspace") == normalized
    assert store.get("draft", _KEY, "workspace") == normalized


def test_invalid_input_does_not_replace_valid_cache(tmp_path):
    store = ProductVisualAssetStore(tmp_path)
    normalized = store.save("draft", _KEY, _image_bytes(), "workspace")
    for invalid in [b"", b"not an image", normalized[: len(normalized) // 2]]:
        with pytest.raises(ValueError, match="decodable image"):
            store.save("draft", _KEY, invalid, "workspace")
        assert store.get("draft", _KEY, "workspace") == normalized


def test_accepts_existing_1600_square_jpeg(tmp_path):
    store = ProductVisualAssetStore(tmp_path)
    store.save("draft", _KEY, _image_bytes(), "workspace")
    (cached_file,) = tmp_path.rglob("*.jpg")
    content = _image_bytes(size=(1600, 1600), format="JPEG")
    cached_file.write_bytes(content)
    assert store.get("draft", _KEY, "workspace") == content


def test_untrusted_ids_cannot_escape_output_root(tmp_path):
    root = tmp_path / "output"
    store = ProductVisualAssetStore(root)
    source = _image_bytes()
    workspace = r"C:\other\..\CON: "
    draft = "../../outside/asset"
    for fingerprint in ["../" + _KEY, "g" * 64, _KEY[:-1], _KEY + "\n"]:
        with pytest.raises(ValueError, match="fingerprint"):
            store.get(draft, fingerprint, workspace)
        with pytest.raises(ValueError, match="fingerprint"):
            store.save(draft, fingerprint, source, workspace)
    assert not root.exists()

    normalized = store.save(draft, _KEY, source, workspace)
    (cached_file,) = tmp_path.rglob("*.jpg")
    assert cached_file.resolve().is_relative_to(root.resolve())
    assert store.get(draft, _KEY, workspace) == normalized
    assert store.get(draft, _KEY, "CON") is None


def test_symlinked_entry_is_rejected_for_reads_and_writes(tmp_path):
    output = tmp_path / "output"
    store = ProductVisualAssetStore(output)
    source = _image_bytes()
    normalized = store.save("draft", _KEY, source, "workspace")
    (cached_file,) = output.rglob("*.jpg")
    outside = tmp_path / "outside.jpg"
    cached_file.replace(outside)
    try:
        cached_file.symlink_to(outside)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")

    with pytest.raises(ValueError, match="unsafe"):
        store.get("draft", _KEY, "workspace")
    with pytest.raises(ValueError, match="unsafe"):
        store.save("draft", _KEY, source, "workspace")
    assert outside.read_bytes() == normalized


def test_concurrent_same_key_saves_leave_complete_jpeg(tmp_path):
    store = ProductVisualAssetStore(tmp_path)
    source = _image_bytes()
    expected = store.save("draft", _KEY, source, "workspace")

    def save_and_read(_):
        assert store.save("draft", _KEY, source, "workspace") == expected
        assert store.get("draft", _KEY, "workspace") == expected

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(save_and_read, range(16)))
    assert not list(tmp_path.rglob("*.tmp"))
    assert len(list(tmp_path.rglob("*.jpg"))) == 1
    assert store.get("draft", _KEY, "workspace") == expected
