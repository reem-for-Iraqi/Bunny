import unittest
from telethon import Button, types
from utils.ui import styled_button


class ButtonStyles(unittest.TestCase):
	def test_native_colors_preserve_text_and_callback(self):
		neutral = Button.inline('Action', b'action')
		for flag in ('bg_primary', 'bg_success', 'bg_danger'):
			with self.subTest(flag=flag):
				button = styled_button('Action', b'action', **{flag: True})
				self.assertIsInstance(button, types.KeyboardButtonCallback)
				self.assertEqual(button.text, neutral.text)
				self.assertEqual(button.data, neutral.data)
				self.assertTrue(getattr(button.style, flag))
				self.assertTrue(bytes(button))

	def test_default_button_has_no_style(self):
		self.assertIsNone(Button.inline('Back', b'back').style)
