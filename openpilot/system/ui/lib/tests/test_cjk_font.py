from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from openpilot.common.parameterized import parameterized
from openpilot.common.test import OpenpilotTestCase
from openpilot.system.ui.lib import application
from openpilot.system.ui.lib.application import CJK_LAST_RESORT_FONT, NOTO_FONTS, GuiApplication, font_for_text, text_has_cjk

INTER: Any = SimpleNamespace(name="inter")


class FakeFonts:
  """Stands in for raylib's font loading. Like raylib, leaves out glyphs the file doesn't have."""
  def __init__(self, noto_chars: str):
    self.noto_chars = set(noto_chars) | set(map(chr, range(32, 127)))
    self.fail = False
    self.loaded: list[tuple[str, int]] = []
    self.unloaded: list[int] = []

  def load(self, path, size, codepoints, count):
    name = path.rsplit("/", 1)[-1]
    self.loaded.append((name, size))
    if self.fail:
      return SimpleNamespace(texture=SimpleNamespace(id=0), glyphCount=0)
    found = [c for c in codepoints if name == CJK_LAST_RESORT_FONT or chr(c) in self.noto_chars]
    assert found, "raylib can crash when a font has none of the characters"
    return SimpleNamespace(texture=SimpleNamespace(id=100 + len(self.loaded)), glyphCount=len(found), name=name)

  def unload(self, font):
    self.unloaded.append(font.texture.id)

  @property
  def atlases(self) -> list[str]:
    return [name for name, size in self.loaded if size == application.CJK_FONT_SIZE]


class TestCjkFont(OpenpilotTestCase):
  app: Any

  def setUp(self):
    super().setUp()
    self.fonts = FakeFonts("中山")
    # don't let a second app open a window or take over raylib's log callback
    with patch.multiple(GuiApplication, _set_log_callback=lambda _: None, _calculate_auto_scale=lambda _: 1.0):
      self.app = GuiApplication(100, 100)
    self.language = SimpleNamespace(language="en", requires_font_fallback=lambda: self.language.language != "en")
    for p in (
      patch.multiple(application.rl, create=True, is_window_ready=lambda: True, load_font_ex=self.fonts.load, unload_font=self.fonts.unload,
                     set_texture_filter=lambda *_: None, get_font_default=lambda: SimpleNamespace(texture=SimpleNamespace(id=1))),
      patch.object(application, "gui_app", self.app),
      patch.object(application, "multilang", self.language),
    ):
      p.start()
      self.addCleanup(p.stop)

  @parameterized.expand([("I-5",), ("Main Street",), ("",)])
  def test_not_cjk(self, text):
    assert not text_has_cjk(text)
    assert font_for_text(INTER, text) is INTER

  @parameterized.expand([("人民路",), ("G107 国道",), ("南京西路·中山",), ("Ａ",)])
  def test_cjk(self, text):
    assert text_has_cjk(text)

  def test_uses_noto_only_when_it_has_every_glyph(self):
    assert self.app.cjk_font_for("中山").name == NOTO_FONTS["zh-CHS"]
    assert self.app.cjk_font_for("中山路").name == CJK_LAST_RESORT_FONT

  def test_noto_without_any_of_the_glyphs(self):
    assert self.app.cjk_font_for("路口").name == CJK_LAST_RESORT_FONT

  def test_language_picks_the_noto_font(self):
    self.language.language = "ja"
    assert self.app.cjk_font_for("中山").name == NOTO_FONTS["ja"]

  def test_translated_text_uses_the_fallback_font(self):
    self.language.language = "zh-CHS"
    fallback = SimpleNamespace(name="fallback")
    self.app._fallback_fonts["zh-CHS"] = fallback
    with patch.object(application, "_translation_chars", lambda _: frozenset("中山")):
      assert font_for_text(INTER, "中山") is fallback
      assert font_for_text(INTER, "人民路") is self.app.cjk_font_for("人民路")

  def test_rebuilds_only_for_new_characters(self):
    first = self.app.cjk_font_for("人民路")
    assert self.app.cjk_font_for("人民") is first
    assert len(self.fonts.atlases) == 1
    assert self.app.cjk_font_for("国道") is not first
    assert len(self.fonts.atlases) == 2

  def test_old_atlas_survives_until_the_next_frame(self):
    first = self.app.cjk_font_for("人民路")
    self.app.cjk_font_for("国道")
    assert first.texture.id not in self.fonts.unloaded
    self.app._unload_retired_fonts()
    assert first.texture.id in self.fonts.unloaded

  def test_failure_keeps_the_old_font_and_is_not_retried(self):
    first = self.app.cjk_font_for("人民路")
    self.fonts.fail = True
    assert self.app.cjk_font_for("国道") is first
    attempts = len(self.fonts.loaded)
    assert self.app.cjk_font_for("国道") is first
    assert len(self.fonts.loaded) == attempts

  def test_no_window(self):
    with patch.object(application.rl, "is_window_ready", lambda: False):
      assert self.app.cjk_font_for("人民路") is None
      assert font_for_text(INTER, "人民路") is INTER
