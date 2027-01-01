import unittest

from telethon import Button

from utils.ui import styled_button


class ButtonStyles(unittest.TestCase):
	def test_screens_are_literal_text(self):
		# البند 56: لا نجوم حرفية في نصوص الشاشات، وبلا parse_mode.
		import inspect

		from handlers.owner import advanced, members
		from handlers.user import settings
		for module in (settings, members, advanced):
			source = inspect.getsource(module)
			self.assertNotIn(chr(34).join(["f", "**"]), source)
			self.assertNotIn("f'**", source)

	def test_native_colors_preserve_text_and_callback(self):
		neutral = Button.inline('Action', b'action')
		for flag in ('bg_primary', 'bg_success', 'bg_danger'):
			with self.subTest(flag=flag):
				button = styled_button('Action', b'action', **{flag: True})
				self.assertIs(type(button), type(neutral))
				self.assertEqual(button.text, neutral.text)
				actual, expected = button.to_dict(), neutral.to_dict()
				actual.pop('style', None)
				expected.pop('style', None)
				self.assertEqual(actual, expected)
				for color in ('bg_primary', 'bg_success', 'bg_danger'):
					self.assertEqual(bool(getattr(button.style, color)), color == flag)
				self.assertTrue(bytes(button))

	def test_default_button_has_no_color(self):
		style = Button.inline('Back', b'back').style
		for flag in ('bg_primary', 'bg_success', 'bg_danger'):
			self.assertFalse(getattr(style, flag, False))
