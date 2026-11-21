import { ref } from "vue";

// 访问凭据只保存在内存：App 登录时写入，证据回看等子组件只读。
// 不用 provide/inject，是因为这些组件还会在测试里被单独挂载。
export const token = ref("");

export interface ApiRecovery {
  action?: string;
  never_replace_idempotency_key?: boolean;
  current_version?: number;
  current_revision?: number | null;
  [key: string]: unknown;
}

export class ApiError extends Error {
  constructor(
    message: string,
    public readonly status: number,
    public readonly code?: string,
    public readonly recovery?: ApiRecovery,
    public readonly currentVersion?: number,
    public readonly currentRevision?: number | null,
  ) {
    super(message);
  }
}

import type { WorkspaceCapabilities } from "./workspace-capabilities";
export type { WorkspaceCapabilities } from "./workspace-capabilities";

// 服务端判定的工作台能力。它只决定入口是否显示；每个写动作仍由后端独立授权。
export const capabilities = ref<Partial<WorkspaceCapabilities>>({});
