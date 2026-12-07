"""LiDAR substation massing models: footprint -> clip -> classify -> height raster + simplified mesh + manifest.

Everything this package writes is "estimated from LiDAR, not a survey". Unknown heights are no-data, never 0 m.
"""
LABEL = "estimated from LiDAR, not a survey"
SCHEMA = "data-grid-gb.lidar-substation.v1"
VERSION = "0.1.0"
