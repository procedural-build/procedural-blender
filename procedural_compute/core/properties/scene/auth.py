###########################################################
# Blender Addon for Procedural Cloud-based Design Tools
# Copyright (C) 2020, Procedural (ApS) Denmark
# License : procedural.build license
# Version : 1.2
# Web     : www.procedural.build
###########################################################


import bpy


class SCENE_PROPS_COMPUTE_CORE_AUTH(bpy.types.PropertyGroup):
    # Accounts session and the compute gateway.
    accounts_host: bpy.props.StringProperty(name="Accounts", default='http://localhost:8090', description="auth-accounts-service URL")
    host: bpy.props.StringProperty(name="Gateway", default='http://localhost:8000', description="compute-api-gateway URL")
    company_id: bpy.props.StringProperty(name="Company ID", default='', description="Accounts company id or slug sent as X-Company-Id")
    companies: bpy.props.StringProperty(name="Companies", default='', description="Companies returned at login")
    username: bpy.props.StringProperty(name="Username", default='', description="Accounts username")
    password: bpy.props.StringProperty(name="Password", default='', description="Accounts password")
    access_token: bpy.props.StringProperty(name="Access Token", default='', description="Bearer access token")
    refresh_token: bpy.props.StringProperty(name="Refresh Token", default='', description="Refresh token kept in memory after login")
    expire_time: bpy.props.StringProperty(name="Expires in", default='', description="Token expires in seconds")


    def draw_menu(self, layout):
        L = layout.box()

        L.row().label(text="Authentication")

        L.row().prop(self, "accounts_host")
        L.row().prop(self, "host")
        L.row().prop(self, "company_id")
        if self.companies:
            L.row().label(text=self.companies)
        L.row().prop(self, "username")
        L.row().prop(self, "password")

        split = L.split()
        col = split.column()
        col.operator("scene.compute_operators_core", text="Login").command = "login"
        col = split.column()
        col.operator("scene.compute_operators_core", text="Refresh").command = "refresh"

        row = L.row()
        row.prop(self, "access_token", text="token")
        row.enabled = False
        row = L.row()
        row.prop(self, "expire_time", text="expires in (s)")
        row.enabled = False

bpy.utils.register_class(SCENE_PROPS_COMPUTE_CORE_AUTH)

##############
# Point from Scene to ODS variables
#bpy.types.Scene.COMPUTE_AUTH = bpy.props.PointerProperty(type=COMPUTE_CORE_AUTH)