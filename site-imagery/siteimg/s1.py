"""Sentinel-1 radar (Planetary Computer, sentinel-1-rtc): a view that sees through cloud, and a standing-water estimate.

Calm open water reflects the radar away and shows dark. So do smooth tarmac, some panel faces and radar shadow, so
the water layer is an estimate, never a flood map.
"""
import numpy as np

WATER_DB = -18.0        # VV backscatter below this is drawn as possible standing water (an estimate)
DB_MIN, DB_MAX = -25.0, 0.0


def to_db(linear):
    with np.errstate(divide='ignore', invalid='ignore'):
        return 10.0 * np.log10(np.where(linear > 0, linear, np.nan))


def radar_rgba(db, valid):
    g = np.clip((np.nan_to_num(db, nan=DB_MIN) - DB_MIN) / (DB_MAX - DB_MIN), 0, 1)
    out = np.zeros((4,) + db.shape, dtype='uint8')
    ok = valid & np.isfinite(db)
    v = np.round(g * 255).astype('uint8')
    out[0], out[1], out[2] = v, v, v
    out[3] = np.where(ok, 255, 0)
    out[:3][:, ~ok] = 0
    return out


def water_rgba(db, valid):
    ok = valid & np.isfinite(db)
    wet = ok & (db < WATER_DB)
    out = np.zeros((4,) + db.shape, dtype='uint8')
    out[0][wet], out[1][wet], out[2][wet], out[3][wet] = 40, 140, 255, 170
    n = int(ok.sum())
    return out, {'valid_cells': n, 'share_radar_dark': round(int(wet.sum()) / n, 4) if n else None,
                 'rule': 'VV backscatter < %.0f dB, an estimate: water, smooth surfaces and radar shadow all show dark' % WATER_DB}
