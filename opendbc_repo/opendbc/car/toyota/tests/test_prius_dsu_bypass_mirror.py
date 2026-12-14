import pytest

from opendbc.car import gen_empty_fingerprint, structs
from opendbc.car.toyota import dsu_bypass
from opendbc.car.toyota.values import CAR

# JDM ZVW50 (TSS-P) with the stock DSU connected: camera FW is not a late 8646F4705* unit
PRIUS_FW = (
  (structs.CarParams.Ecu.eps, 0x7a1, b'8965B47021\x00\x00\x00\x00\x00\x00'),
  (structs.CarParams.Ecu.fwdCamera, 0x750, b'8646F4701300\x00\x00\x00\x00'),
  (structs.CarParams.Ecu.fwdRadar, 0x750, b'8821F4702000\x00\x00\x00\x00'),
)


def _fw():
  fws = []
  for ecu, addr, version in PRIUS_FW:
    sub = 0x6d if ecu == structs.CarParams.Ecu.fwdCamera else 0xf if ecu == structs.CarParams.Ecu.fwdRadar else 0
    fws.append(structs.CarParams.CarFw(ecu=ecu, address=addr, subAddress=sub, fwVersion=version, brand='toyota', bus=0))
  return fws


@pytest.mark.parametrize('mirrored,expected', ((True, False), (False, True)))
def test_prius_stock_dsu_startup_mirror_is_not_a_dsu_bypass(mirrored, expected):
  fp = gen_empty_fingerprint()
  fp[0].update({0xAA: 8, 0x262: 8, 0x1D3: 8, 0x2E4: 5, 0x4CB: 8} | ({0x343: 8} if mirrored else {}))
  fp[2].update(fp[0] if mirrored else {0x343: 8, 0x2E4: 5})
  assert dsu_bypass.hardware_supported(CAR.TOYOTA_PRIUS, fp, _fw()) is expected
