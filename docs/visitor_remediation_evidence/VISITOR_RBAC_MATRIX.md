# Visitor RBAC Matrix

- **Super Admin / Platform Admin**: 403 Forbidden (tenant-only operations)
- **Organization Owner (`org_owner`)**: Tenant-wide visitor access
- **HR Admin / Manager / Employee / Security**: Governed strictly by `SecurityRole` + `RolePermission` + `SecurityPermission` (`visitors.read`, `visitors.create`, `visitors.update`, `visitors.cancel`, `visitors.check_in`, `visitors.check_out`, or `visitors.*`).
- Legacy `company.hr_settings["roles"]` and implicit `employee`/`manager` fallbacks have been removed (VIS-08).
