"""Zip entries with a fixed timestamp. ZipFile.writestr(name, ...) stamps the current time at 2-second
resolution, so a test that builds the same project twice can get different bytes (and a different digest)
when the two builds straddle a 2-second boundary."""
import zipfile

FIXED_TIME = (2020, 1, 1, 0, 0, 0)


def put(z: zipfile.ZipFile, name: str, data) -> None:
    z.writestr(zipfile.ZipInfo(name, date_time=FIXED_TIME), data)
