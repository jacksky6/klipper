"""Check supported MCU transports without altering the user's .config."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
if not (REPO / "klippy").is_dir():
    REPO = REPO / "修改专用版klipper" / "klipper"
sys.path.insert(0, str(REPO / "lib" / "kconfiglib"))
import kconfiglib


class Pn532KconfigTests(unittest.TestCase):
    def load_profile(self, suffix=""):
        with patch.dict(os.environ, {"srctree": str(REPO)}):
            config = kconfiglib.Kconfig(str(REPO / "src" / "Kconfig"),
                                       warn_to_stderr=False)
            profile = "stm32g0b1-pn532-uart%s.config" % suffix
            config.load_config(str(REPO / "test" / "configs" / profile))
        return config

    def test_existing_can_profile_keeps_bridge_enabled(self):
        config = self.load_profile()
        self.assertEqual(config.syms["STM32_PN532_UART_BRIDGE"].str_value, "y")
        self.assertEqual(config.syms["CANSERIAL"].str_value, "y")
        self.assertEqual(config.syms["USBSERIAL"].str_value, "n")

    def test_usb_profile_keeps_bridge_enabled(self):
        config = self.load_profile("-usb")
        self.assertEqual(config.syms["STM32_USB_PA11_PA12"].str_value, "y")
        self.assertEqual(config.syms["USBSERIAL"].str_value, "y")
        self.assertEqual(config.syms["CANSERIAL"].str_value, "n")
        self.assertEqual(config.syms["STM32_PN532_UART_BRIDGE"].str_value, "y")

    def test_uart_host_transport_keeps_bridge_disabled(self):
        config = self.load_profile("-usb")
        config.syms["STM32_SERIAL_USART2"].set_value(2)
        config.syms["STM32_PN532_UART_BRIDGE"].set_value(2)
        self.assertEqual(config.syms["SERIAL"].str_value, "y")
        self.assertEqual(config.syms["STM32_PN532_UART_BRIDGE"].str_value, "n")

    def test_other_can_pin_mapping_keeps_bridge_disabled(self):
        config = self.load_profile()
        config.syms["STM32_CANBUS_PA11_PA12"].set_value(2)
        config.syms["STM32_PN532_UART_BRIDGE"].set_value(2)
        self.assertEqual(config.syms["STM32_CANBUS_PA11_PA12"].str_value, "y")
        self.assertEqual(config.syms["STM32_PN532_UART_BRIDGE"].str_value, "n")

    def test_different_mcu_keeps_bridge_disabled(self):
        config = self.load_profile("-usb")
        config.syms["MACH_STM32G0B0"].set_value(2)
        config.syms["STM32_PN532_UART_BRIDGE"].set_value(2)
        self.assertEqual(config.syms["MACH_STM32G0B0"].str_value, "y")
        self.assertEqual(config.syms["STM32_PN532_UART_BRIDGE"].str_value, "n")


if __name__ == "__main__":
    unittest.main()
