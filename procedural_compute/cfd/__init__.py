###########################################################
# Blender Addon for Procedural Cloud-based Design Tools
# Copyright (C) 2021, Procedural
# License : procedural.build license
# Version : 1.2
# Web     : www.procedural.build
###########################################################


import bpy

# The core package defines Scene.Compute, which the CFD properties point at;
# importing it first keeps the two packages from initialising each other in a
# circle when this package is imported on its own.
import procedural_compute.core

import procedural_compute.cfd.properties as properties
import procedural_compute.cfd.operators as operators
import procedural_compute.cfd.menus as menus

from procedural_compute.cfd.menus.scene import drawBasic as drawSceneMenu
from procedural_compute.cfd.menus.object import drawBasic as drawObjectMenu
from procedural_compute.cfd.jobs import resume_monitor


def menu_add_cfdbb(self, context):
    return self.layout.operator("mesh.add_cfdbb", text="CFD-Domain", icon='MESH_CUBE')


def register():
    from procedural_compute.core import jobs
    jobs.add_resume_hook(resume_monitor)
    bpy.types.VIEW3D_MT_mesh_add.append(menu_add_cfdbb)
    #-----------------
    bpy.types.SCENE_PT_COMPUTE.append(drawSceneMenu)
    bpy.types.OBJECT_PT_COMPUTE.append(drawObjectMenu)
    return


def unregister():
    from procedural_compute.core import jobs
    jobs.remove_resume_hook(resume_monitor)
    bpy.types.VIEW3D_MT_mesh_add.remove(menu_add_cfdbb)
    #-----------------
    bpy.types.SCENE_PT_COMPUTE.remove(drawSceneMenu)
    bpy.types.OBJECT_PT_COMPUTE.remove(drawObjectMenu)
    return
