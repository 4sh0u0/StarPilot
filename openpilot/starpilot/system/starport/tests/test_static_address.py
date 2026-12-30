from openpilot.starpilot.system.starport.network import static_address


def test_static_address_sits_beside_the_dongle():
  assert static_address("10.42.1.1") == "10.42.1.77"
  assert static_address("192.168.180.77") == "192.168.180.78"
  assert static_address("8.8.8.8") == "" and static_address("nonsense") == ""
