###########################################################
# Blender Addon for Procedural Cloud-based Design Tools
# Copyright (C) 2021, Procedural
# License : procedural.build license
# Version : 1.2
# Web     : www.procedural.build
###########################################################


import sys

import bpy

from .potential import potentialFoam
from .simple import simpleFoam

# OpenFOAM 14 runs every solver through foamRun, which selects a solver
# module with the `solver` entry in system/controlDict.
solver_modules = {
    "incompressibleFluid": simpleFoam,
    "fluid": simpleFoam,
    "potentialFoam": potentialFoam,
}


def get_solver(name: str):
    """The case template class used by a solver module"""
    try:
        return solver_modules[name]
    except KeyError:
        return getattr(sys.modules[__name__], name)
