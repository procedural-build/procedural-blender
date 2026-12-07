###########################################################
# Blender Addon for Procedural Cloud-based Design Tools
# Copyright (C) 2021, Procedural
# License : procedural.build license
# Version : 1.2
# Web     : www.procedural.build
###########################################################

"""Colour maps for the probe results.

The names follow the ParaView presets. A map is a list of control points at
positions 0..1, interpolated linearly in sRGB (ParaView's RGB-space presets
behave the same; "Cool to Warm" is interpolated in Lab there, which is
visually close after the white midpoint below).
"""

DEFAULT_COLOR_SCALE = "X Ray"

def _rgb(r, g, b):
    """A colour from 0-255 channels"""
    return (r / 255.0, g / 255.0, b / 255.0)

COLOR_SCALES = {
    "X Ray": [
        (0.0, (0.0, 0.0, 0.0)),
        (1.0, (1.0, 1.0, 1.0)),
    ],
    "Cool to Warm": [
        (0.0, (0.230, 0.299, 0.754)),
        (0.5, (0.865, 0.865, 0.865)),
        (1.0, (0.706, 0.016, 0.150)),
    ],
    "Rainbow Uniform": [
        (0.00, (0.0, 0.0, 1.0)),
        (0.25, (0.0, 1.0, 1.0)),
        (0.50, (0.0, 1.0, 0.0)),
        (0.75, (1.0, 1.0, 0.0)),
        (1.00, (1.0, 0.0, 0.0)),
    ],
    "Blue to Red Rainbow": [
        (0.0, (0.0, 0.0, 1.0)),
        (0.5, (0.0, 1.0, 0.0)),
        (1.0, (1.0, 0.0, 0.0)),
    ],
    "Black-Body Radiation": [
        (0.0, (0.000, 0.000, 0.000)),
        (0.4, (0.902, 0.000, 0.000)),
        (0.8, (1.000, 0.902, 0.196)),
        (1.0, (1.000, 1.000, 1.000)),
    ],
    # Diverging map for signed fields such as pressure
    "Blue Orange": [
        (0.00, _rgb(33, 102, 172)),
        (0.25, _rgb(146, 197, 222)),
        (0.50, _rgb(247, 247, 247)),
        (0.75, _rgb(241, 173, 102)),
        (1.00, _rgb(217, 118, 25)),
    ],
    # Perceptually uniform maps, sampled from matplotlib
    "Inferno": [
        (0.0, (0.001462, 0.000466, 0.013866)),
        (0.1, (0.087411, 0.044556, 0.224813)),
        (0.2, (0.258234, 0.038571, 0.406485)),
        (0.3, (0.416331, 0.090203, 0.432943)),
        (0.4, (0.578304, 0.148039, 0.404411)),
        (0.5, (0.735683, 0.215906, 0.330245)),
        (0.6, (0.865006, 0.316822, 0.226055)),
        (0.7, (0.954506, 0.468744, 0.099874)),
        (0.8, (0.987622, 0.645320, 0.039886)),
        (0.9, (0.964394, 0.843848, 0.273391)),
        (1.0, (0.988362, 0.998364, 0.644924)),
    ],
    "Turbo": [
        (0.0, (0.189950, 0.071760, 0.232170)),
        (0.1, (0.269670, 0.348780, 0.796310)),
        (0.2, (0.244270, 0.609370, 0.996970)),
        (0.3, (0.097500, 0.837140, 0.803420)),
        (0.4, (0.275970, 0.970920, 0.516530)),
        (0.5, (0.643620, 0.989990, 0.233560)),
        (0.6, (0.883310, 0.865530, 0.217190)),
        (0.7, (0.996070, 0.642770, 0.191650)),
        (0.8, (0.940840, 0.355660, 0.070310)),
        (0.9, (0.764760, 0.143740, 0.010410)),
        (1.0, (0.479600, 0.015830, 0.010550)),
    ],
}


def color_scale_names():
    """The preset names, in panel order"""
    return list(COLOR_SCALES)


def control_points(name):
    """The control points of *name*, falling back to the default map"""
    return COLOR_SCALES.get(name) or COLOR_SCALES[DEFAULT_COLOR_SCALE]


def sample(name, value):
    """Return the ``(r, g, b)`` colour of *name* at *value* in 0..1.

    Values outside the range take the colour of the nearest end, so a large
    result set does not need its exact minimum and maximum to be measured
    before it can be drawn.
    """
    value = 0.0 if value < 0.0 else (1.0 if value > 1.0 else float(value))
    points = control_points(name)

    for index in range(len(points) - 1):
        start_position, start_color = points[index]
        end_position, end_color = points[index + 1]
        if value <= end_position:
            span = end_position - start_position
            fraction = 0.0 if span == 0 else (value - start_position) / span
            return tuple(
                start_color[i] + (end_color[i] - start_color[i]) * fraction for i in range(3)
            )

    return points[-1][1]


def apply(name, values):
    """Map each value in 0..1 to an ``(r, g, b)`` colour"""
    return [sample(name, value) for value in values]
