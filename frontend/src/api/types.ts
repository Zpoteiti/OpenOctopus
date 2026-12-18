import type { components, paths } from './openapi'

export type User = components['schemas']['User']
export type Session = components['schemas']['Session']
export type DelegateSession = components['schemas']['DelegateSession']
export type Effort = components['schemas']['Effort']
export type MessageAttachmentRef = components['schemas']['MessageAttachmentRef']
export type AuthResponse =
  paths['/api/auth/login']['post']['responses'][200]['content']['application/json']
export type RegisterRequest =
  paths['/api/auth/register']['post']['requestBody']['content']['application/json']
export type LoginRequest =
  paths['/api/auth/login']['post']['requestBody']['content']['application/json']
export type Device = components['schemas']['Device']
export type DeviceConfig = components['schemas']['DeviceConfig']
export type DeviceConfigPatch = components['schemas']['DeviceConfigPatch']
export type McpServerConfig = components['schemas']['McpServerConfig']
export type DeviceMcpServerConfigView = components['schemas']['DeviceMcpServerConfigView']
export type AdminConfig = components['schemas']['AdminConfig']
export type AdminUser = components['schemas']['AdminUser']
export type UsageSummary = components['schemas']['UsageSummaryResponse']
export type DailyUsagePoint = components['schemas']['DailyUsagePoint']
export type WeeklyUsagePoint = components['schemas']['WeeklyUsagePoint']
export type CumulativeUsagePoint = components['schemas']['CumulativeUsagePoint']
export type ServerMcpServerConfig = components['schemas']['ServerMcpServerConfig']
export type CronSchedule = components['schemas']['CronJobSummary']['schedule']
export type CronJobSummary = components['schemas']['CronJobSummary']
export type CronJob = components['schemas']['CronJobResponse']
export type CronJobPage = components['schemas']['CronJobsResponse']

export type ConnectionAuth = Required<components['schemas']['ConnectionAuth']>
export type CapabilityItem = components['schemas']['CapabilityItem']
export type PluginCatalogItem = components['schemas']['PluginCatalogItem']
export type PluginEnableRequest = components['schemas']['PluginEnableRequest']
export type PluginEnableResult = components['schemas']['PluginEnableResult']
export type PluginPatchRequest = components['schemas']['PluginPatchRequest']
export type PluginOptionView = components['schemas']['PluginOptionView']
export type PluginStatus = components['schemas']['PluginStatus']
export type McpConnection = Omit<components['schemas']['ConnectionView'], 'config' | 'auth' | 'scope'> & {
  config: ServerMcpServerConfig
  auth: ConnectionAuth
  scope?: components['schemas']['ConnectionView']['scope']
}
