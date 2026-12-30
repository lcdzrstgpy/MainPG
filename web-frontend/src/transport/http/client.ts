import { hasRunningTask } from "../../shared/runtime/taskActivity";

type HttpMethod = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";

type RequestOptions = {
  method?: HttpMethod;
  body?: unknown;
  token?: string;
  /** 覆盖默认超时（毫秒）。用于外部慢接口（如 1688 图搜），默认 30s 不够时单独放宽。 */
  timeoutMs?: number;
  /** 中止信号：切换会话/组件卸载时主动取消在飞请求。 */
  signal?: AbortSignal;
};

const TOKEN_KEY = "wh_demo_token";
const ACCOUNT_KEY = "wh_demo_account";

function apiBaseUrl() {
  return (import.meta.env.VITE_API_BASE_URL ?? "").replace(/\/$/, "");
}

/** 给原始 fetch/EventSource 用的完整地址（绕开 httpJson 的场景：上传、SSE、图片直链） */
export function apiUrl(path: string) {
  return `${apiBaseUrl()}${path.startsWith("/") ? path : `/${path}`}`;
}

/** 本地后端健康端点。打包版同源直连（8010）；开发态需 vite 代理 /health 转发。 */
export function backendHealthUrl(): string {
  return `${apiBaseUrl()}/health`;
}

function authToken(explicitToken?: string) {
  return explicitToken ?? window.localStorage.getItem(TOKEN_KEY) ?? "";
}

export function getAuthToken() {
  return window.localStorage.getItem(TOKEN_KEY) ?? "";
}

export function getAuthAccount<T>() {
  try {
    return JSON.parse(window.localStorage.getItem(ACCOUNT_KEY) ?? "null") as T | null;
  } catch {
    return null;
  }
}

export function saveAuthSession(token: string, account: unknown) {
  window.localStorage.setItem(TOKEN_KEY, token);
  window.localStorage.setItem(ACCOUNT_KEY, JSON.stringify(account ?? {}));
}

export function clearAuthSession() {
  window.localStorage.removeItem(TOKEN_KEY);
  window.localStorage.removeItem(ACCOUNT_KEY);
}

/**
 * Release the remote single-device session before forgetting the local bearer
 * token. This avoids leaving an account locked after a real session expiry.
 */
export async function releaseAuthSession(): Promise<void> {
  const token = getAuthToken();
  try {
    if (token) {
      await fetch(`${apiBaseUrl()}/api/customer/logout`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
      });
    }
  } catch {
    // A failed remote release must not block the local sign-out.
  } finally {
    clearAuthSession();
  }
}

const SESSION_EXPIRED_EVENT = "auth:session-expired";

/** 通知应用层登录状态已失效（登录超时 / 远程会话缺失 / 被顶替），用于自动返回登录页。 */
export function notifySessionExpired(reason?: string): void {
  window.dispatchEvent(new CustomEvent(SESSION_EXPIRED_EVENT, { detail: reason || "" }));
}

/** 会话失效关键词：401 + 命中其一才判定登录失效（裸 401 不算）。 */
const SESSION_EXPIRED_DETAIL =
  /login session expired|remote customer session is missing|invalid bearer token|missing bearer token|session revoked/i;

/** 业务拒绝（密码错/验证码错/账号停用）不是会话过期，不能触发回登录页。 */
const AUTH_BUSINESS_REJECT_DETAIL =
  /invalid (username\/email or password)|invalid or expired (reset token|email code)|a valid 6-digit email code is required|user is not registered on the server|customer account is not active/i;

export function isSessionExpiredDetail(detail: string): boolean {
  return SESSION_EXPIRED_DETAIL.test(detail);
}

export function isSessionExpired(response: Response, detail: string): boolean {
  // 认证入口自身的 401 是业务拒绝（密码错/验证码错/账号停用），不是会话过期，
  // 不能触发回登录页（否则登录页输错密码会被"踢"）。
  if (AUTH_BUSINESS_REJECT_DETAIL.test(detail)) {
    return false;
  }
  // 部分模块（如 profit_activity）会带多个候选令牌重试，遇到 401 会换令牌继续；
  // 裸 401 不足以判定登录失效，必须同时命中明确的会话失效关键词。
  return response.status === 401 && isSessionExpiredDetail(detail);
}

/**
 * 全局 fetch 拦截器：任意接口返回 401（登录会话失效/远程会话缺失）即统一派发
 * auth:session-expired，由 App 回到登录页。
 *
 * 用于兜住未走 httpJson/httpBlob 的裸 fetch 调用（如 product_processing、
 * profit_activity、DailySelectionPage、useChangePoller 等模块自带的 fetch），
 * 避免这些路径在会话过期时只显示"操作失败，请稍后重试"、让用户手动退出重登。
 */
const FETCH_INTERCEPTOR_KEY = "__wh_session_fetch_interceptor__";

/**
 * 多候选令牌重试的请求（如 profit_activity）打在 fetch init 上的标记。
 * 这类请求的 401 可能只是「候选令牌不对、换一个继续」，不能由拦截器就地
 * 判定会话失效——裁决权交给发起方（所有候选都失败后自行 notifySessionExpired）。
 * 标记只存在于 init 对象上（fetch 会忽略未知 init 键），不会发给服务器。
 */
export const AUTH_RETRY_MANAGED = "__whAuthRetryManaged";

const interceptorWindow = window as unknown as Record<string, unknown>;
if (!interceptorWindow[FETCH_INTERCEPTOR_KEY]) {
  interceptorWindow[FETCH_INTERCEPTOR_KEY] = true;
  const originalFetch = window.fetch.bind(window);
  // 认证入口的 401 是业务拒绝（密码/验证码错误），不应触发会话过期回登录页。
  const AUTH_ENTRY_PATH =
    /\/api\/customer\/(login|register|activate|email-code|password-reset|change-password|forgot-password)(\/|$)/i;
  window.fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const response = await originalFetch(input, init);
    const retryManaged = (init as Record<string, unknown> | undefined)?.[AUTH_RETRY_MANAGED] === true;
    if (response.status === 401 && !retryManaged) {
      const url = typeof input === "string" ? input : input instanceof URL ? input.pathname : input.url;
      if (!AUTH_ENTRY_PATH.test(url)) {
        // 与 httpJson/httpBlob 共用同一套判定：裸 401 不足以判定登录失效，
        // 需按响应体确认是真实会话失效，否则带候选令牌重试的模块会在换令牌时被误踢出。
        let detail = "";
        try {
          const body = (await response.clone().json()) as { detail?: unknown } | null;
          if (body && typeof body.detail === "string") detail = body.detail;
        } catch {
          // 非 JSON 响应无法判定会话是否失效，交由调用方处理
        }
        if (isSessionExpired(response, detail)) notifySessionExpired(detail);
      }
    }
    return response;
  };
}

/**
 * 把接口里的「列表字段」收成数组。
 *
 * 后端回空对象（204 / 非 JSON / 网关把错误吞成 `{}`）或字段改名时，`payload.batches`
 * 会是 undefined，下游 `.map` / `[...batches]` 直接抛渲染期异常 —— 这类异常只能靠
 * 错误边界兜，用户看到的是整块页面变成「出错了」。宁可按空列表渲染。
 */
export function asArray<T>(value: unknown): T[] {
  return Array.isArray(value) ? (value as T[]) : [];
}

/**
 * 把服务端/网络错误转换为用户可读的中文提示（不再外露英文）。
 * - 已知业务错误映射为具体中文 + 解决建议；
 * - 纯英文的未知错误兜底为通用中文提示；
 * - 已是中文的提示原样返回；
 * - `settings_revision_conflict` 等仅供内部重试判断的标记保留原文。
 */
export function toUserMessage(raw: string): string {
  const message = String(raw ?? "").trim();
  if (!message) return "操作失败，请稍后重试";
  // 内部判断用标记（乐观锁重试等），不直接展示给用户，保留原文
  if (message.includes("settings_revision_conflict")) return message;
  // Temu 网关拒绝：后端已用中文包好并附上上游原话，必须原样展示。
  // 否则下面的英文规则（is required / not found …）会把它改掉，用户永远看不到真正原因。
  if (message.startsWith("Temu 拒绝了这次提交")) return message;
  // 登录会话失效
  if (
    /remote customer session is missing/i.test(message) ||
    /login session expired/i.test(message) ||
    /invalid bearer token/i.test(message) ||
    /missing bearer token/i.test(message) ||
    /session (has )?expired/i.test(message)
  ) {
    return "登录状态已过期，请退出后重新登录";
  }

  // ---- 注册 / 登录 / 邮箱验证码 ----
  // 后端这批 detail 全是英文，原先一条都不匹配，用户在注册页无论遇到哪种失败
  // 都只看到「操作失败，请稍后重试」——邀请码错、邮箱已注册、验证码过期完全分不清。
  if (/invitation code has been used up/i.test(message)) return "这个邀请码的名额已经用完了，请找对接人要一个新的";
  if (/invitation code has expired/i.test(message)) return "邀请码已过期，请找对接人要一个新的";
  if (/invitation code is invalid/i.test(message)) return "邀请码不正确，请核对后重新填写";
  if (/invitation code is required/i.test(message)) return "请填写邀请码";
  if (/please wait 60 seconds before requesting another email code/i.test(message)) {
    return "验证码刚发过，请 60 秒后再点一次";
  }
  if (/too many email code requests/i.test(message)) return "这个邮箱获取验证码太频繁了（1 小时最多 5 次），请过一会儿再试";
  if (/too many invalid email code attempts/i.test(message)) return "验证码错误次数太多，请重新获取一个新的验证码";
  if (/invalid or expired email code/i.test(message)) return "邮箱验证码不正确或已过期，请重新获取验证码";
  if (/a valid 6-digit email code is required/i.test(message)) return "请输入 6 位数字验证码";
  if (/verification email could not be sent|email verification service is not configured/i.test(message)) {
    return "验证码邮件发送失败，请稍后重试；一直失败请把提示发给我们";
  }
  if (/username or email already exists/i.test(message)) {
    return "这个用户名或邮箱已经注册过了，可以直接登录；忘记密码就在登录页点「忘记密码？」重置";
  }
  // ---- 登录与会话 ----
  if (/too many failed login attempts/i.test(message)) return "登录失败次数过多，请 15 分钟后再试";
  if (/session revoked/i.test(message)) return "你的账号已在其他设备登录，本机已退出";
  if (/login session expired|invalid bearer token|missing bearer token/i.test(message)) return "登录状态已失效，请重新登录";
  // ---- 修改用户名 ----
  if (/username is required/i.test(message)) return "请输入新的用户名";
  if (/username must be 3-32 characters/i.test(message)) return "用户名需要 3-32 个字符";
  if (/username contains unsupported characters/i.test(message)) return "用户名只能包含中英文、数字、下划线和连字符";
  if (/new username must be different/i.test(message)) return "新用户名不能与当前用户名相同";
  if (/username already taken/i.test(message)) return "这个用户名已被占用，换一个试试";
  if (/username can only be changed once every 30 days/i.test(message)) return "30 天内只能修改一次用户名，过段时间再来";
  if (/a verified email is required to change username/i.test(message)) return "当前账号没有绑定邮箱，无法修改用户名";
  if (/missing account/i.test(message)) return "账号信息缺失，请重新登录后再试";
  if (/password must be at least 6 characters/i.test(message)) return "密码至少 6 位，请重新设置";
  if (/a valid email is required/i.test(message)) return "邮箱格式不正确，请检查后重新填写";
  if (/account not found/i.test(message)) return "找不到这个账号，请确认用户名或邮箱有没有写错";
  if (/customer account is not active|user account is not active/i.test(message)) return "这个账号已被停用，请联系对接人";
  if (/user is not registered on the server/i.test(message)) return "这个账号还没有在服务器上注册，请先用邮箱注册";
  if (/invalid or expired reset token/i.test(message)) return "重置链接已失效，请回登录页重新获取验证码";

  // ---- 浏览器插件 ----
  if (/plugin session is offline|invalid plugin session|plugin session not found|missing plugin session/i.test(message)) {
    return "插件和工作台的连接断开了，请在插件面板点「连接插件」重连";
  }
  if (/at most two active capture batches/i.test(message)) return "插件采集同时最多跑 2 个批次，请等前面的批次结束后再试";
  if (/plugin queue is unavailable/i.test(message)) return "插件采集服务暂不可用，请稍后重试";

  // ---- 产品库 / 利润活动 ----
  if (/product_id_already_exists/i.test(message)) return "这个商品 ID 在产品库里已经有了，直接编辑那一条就行";
  if (/site_code_already_exists/i.test(message)) return "这个站点已经存在了";
  if (/site_code_invalid|site_code_path_mismatch/i.test(message)) return "站点信息对不上，请刷新页面后重试";
  if (/numeric value (is required|must be positive)|settings value must be numeric/i.test(message)) {
    return "数值填得不对：售价、成本、重量都要填大于或等于 0 的数字";
  }
  if (/only \.xlsx or \.xlsm is supported/i.test(message)) return "只支持 .xlsx 或 .xlsm 格式的表格，请换一个文件";
  if (/no eligible products to dispatch/i.test(message)) return "没有可提交的产品，请检查勾选和站点";
  if (/profit_activity_company_write_required/i.test(message)) return "当前账号没有修改公司数据的权限，请联系对接人";
  // 后端把缺失字段用逗号拼在一起返回（如 product_image_required,source_url_required），
  // 只有一个缺失字段时也要给出具体提示，不能落回「操作失败」。
  if (/^[a-z_]+_required(?:,[a-z_]+_required)*$/.test(message)) {
    const labels: Record<string, string> = {
      product_image_required: "商品主图",
      source_url_required: "货源链接",
      source_image_required: "货源图",
      note_required: "备注",
    };
    const missing = message
      .split(",")
      .map((code) => labels[code])
      .filter(Boolean);
    return missing.length
      ? `还缺：${missing.join("、")}，请补齐后再提交`
      : "表格里还缺必填项，请把商品 ID、售价、成本、重量、商品主图和货源链接补齐后再导入";
  }

  // ---- 计费授权（产品处理的「继续处理」/重试等在计费服务侧的鉴权失败）----
  // 这批错误原先只落通用兜底「操作失败，请稍后重试」，用户与客服都无法判断
  // 该重登、该重试还是该等——已知真实案例：令牌失效导致「继续处理」点不动，
  // 退出重新登录即可恢复。逐条映射为可操作提示，区分「重登即可」与「服务抖动」。
  if (/remote billing session was rejected/i.test(message)) {
    return "登录的计费授权已失效（账号可能在别处登录过），请退出后重新登录再试";
  }
  if (/server billing session is unavailable/i.test(message)) {
    return "本地登录状态缺少计费授权（本地服务重启过会出现），请退出后重新登录再试";
  }
  if (/remote billing service is unavailable/i.test(message)) {
    return "计费服务暂时不可用，请稍后重试；一直失败就把提示发给我们";
  }
  if (/remote billing service returned an invalid/i.test(message)) {
    return "计费服务返回异常，请稍后重试；一直失败就把提示发给我们";
  }
  if (/remote billing request was rejected/i.test(message)) {
    return "计费服务拒绝了这次请求，请稍后重试；一直失败就把提示发给我们";
  }

  // ---- POD 定制 ----
  if (/POD billing request was rejected/i.test(message)) return "计费服务拒绝了这次请求，请稍后重试；一直失败就把提示发给我们";
  if (/POD billing service is unavailable/i.test(message)) return "计费服务暂时不可用，请稍后重试；一直失败就把提示发给我们";
  if (/fission plan response failed its contract/i.test(message)) return "识图方案没有通过规则校验，已自动重试一次；再点一次开始裂变，若仍失败请把这条提示发给我们";
  if (/POD billing (permission|authentication) is required/i.test(message)) return "当前账号的 POD 计费权限有问题，请联系对接人";
  if (/POD billing service returned an invalid response/i.test(message)) return "计费服务返回异常，请稍后重试";
  if (/POD template upload is too large/i.test(message)) return "模板图片太大了，请换一张小一点的再传";
  if (/POD scene optimization is not available|POD single-image regeneration is not available/i.test(message)) {
    return "这个版本还不支持该功能";
  }

  // ---- 版本更新（后端这些错误原本原样英文展示在弹窗里）----
  if (/SHA-256 (does not match|mismatch)|size mismatch/i.test(message)) {
    return "更新包校验没通过，通常是下载不完整，请点「重新更新」再试一次";
  }
  // 只匹配自动更新/补丁清单的 manifest 文案（"Update manifest …"/"Patch manifest …"/
  // "… signed manifest"）。不能用裸 /manifest/i：预检保存抛出的
  // "preview manifest references an asset outside its task or draft" 会先命中这里，
  // 被误判成更新问题，并挡住下面预检专有的提示。
  if (/\b(update|patch) manifest\b|signed manifest/i.test(message)) {
    return "更新信息校验失败，请稍后重试；一直失败请把提示发给我们";
  }
  if (/No verified (update|patch) is available to install/i.test(message)) return "没有可安装的更新包，请重新检查更新";
  if (/MainPG-Updater\.exe is missing/i.test(message)) return "更新程序缺失，请重新安装完整版";
  if (/Automatic updates are only available on Windows/i.test(message)) return "当前系统不支持自动更新，请手动下载安装包";
  if (/download returned non-binary data/i.test(message)) return "更新包下载异常，请稍后重试";
  if (/Cross-origin update actions are not allowed/i.test(message)) return "更新请求来源不被允许，请从工作台里点更新";

  // ---- 预检与导出（finalize）----
  // 后端这批 detail 是英文抛出的，原先一条都不匹配：用户做完预检点「完成预检并
  // 导出」时，无论遇到哪种失败都只看到「操作失败，请稍后重试」，既分不清是数据
  // 没处理完、版本过期还是并发冲突，也不知道该做什么。这里逐条给出原因 + 下一步。
  if (/preview finalization exceeded the time budget/i.test(message)) {
    return "图片发布超时了，可以点「仅重试失败图片」再试一次";
  }
  if (/处理前图片尚未同步完成|source (proxy|media) is not ready/i.test(message)) {
    return "这批商品的处理前图片还在同步，所以整单导不出来：请等它们同步完成后再点「完成预检并上架」，或先勾选「只看成功链接」只导出已成功的商品";
  }
  if (/请先将处理前图片加入素材库/i.test(message)) {
    return "有商品的处理前图片还没加入素材库：请先在预检里把来源图加入素材库，或勾选「只看成功链接」只导出已成功的商品";
  }
  if (
    /preview finalization contains drafts that are not exportable|no exportable drafts|task has no exportable rows/i.test(message)
  ) {
    return "这批商品里还有没处理成功的，整单导不出来：请先处理完，或勾选「只看成功链接」只导出已完成商品";
  }
  if (
    /preview revision conflict|preview revision changed during save|expected preview revision is required/i.test(message)
  ) {
    return "预检数据已经被改动过（可能刚保存过，或在另一个窗口改过）：请点「重新加载」核对后再导出";
  }
  if (/task item result version changed before finalization/i.test(message)) {
    return "这批商品的处理结果刚更新过：请点「重新加载」后再导出";
  }
  if (/idempotency key was reused|request conflicts with the stored run/i.test(message)) {
    return "这次导出和上一次重复提交了：请点「重新加载」后重新导出";
  }
  if (
    /finalization run (could not be loaded|not found)|finalization claim changed|publication row is missing|publication claim changed|asset registration could not be loaded/i.test(message)
  ) {
    return "导出任务状态被其他操作改动了：请点「重新加载」后再试一次";
  }
  if (
    /finalization snapshot contains a missing image asset|finalization image has no content hash|manifest references an asset outside|preview image target does not belong|preview image draft not found|preview image task not found|preview save must contain each positive draft id once|main image must be retained in carousel/i.test(message)
  ) {
    return "提交的图片或商品数据和当前任务对不上：请点「重新加载」后再导出；一直失败请把提示截图发给我们";
  }

  // ---- 采集链接（手机端导入 / 分享短链）----
  if (/short link has expired or is invalid/i.test(message)) {
    return "这个分享链接已经失效，请在手机淘宝/1688 里重新分享获取最新链接后再导入";
  }
  if (
    /must be a public Taobao product URL|must be a public 1688 product URL/i.test(message) ||
    /does not contain a (Taobao item|1688 offer) id/i.test(message)
  ) {
    return "链接识别不到商品：请用手机淘宝/1688 的「分享 → 复制链接」重新获取商品链接后再导入";
  }
  if (/source_url is required|source_url must be/i.test(message)) {
    return "缺少商品链接，请重新分享后再导入";
  }

  // ---- 其它 ----
  if (/unsupported miaoshou template kind/i.test(message)) return "妙手导出的模板类型不对，请选择「服饰类」或「非服饰类」";
  if (/uploaded material is too large/i.test(message)) return "上传的文件太大了，请换小一点的文件再传";
  if (/selected model does not support chat/i.test(message)) return "当前选择的模型不支持对话，请换一个模型再试";
  if (/asset is unavailable/i.test(message)) return "相关素材暂时不可用，请稍后重试；一直失败请联系对接人";
  if (/title must be a string/i.test(message)) return "提交的数据格式不对，请刷新页面后重试";
  if (/missing asset token/i.test(message)) return "素材授权已失效，请重新进入该页面再试";
  if (/\bis not configured\b/i.test(message)) return "相关服务还没配置好，请联系对接人处理";
  if (/provider is unavailable/i.test(message)) return "上游服务暂时不可用，请稍后重试";

  // 账号或密码错误
  if (/invalid username\/email or password/i.test(message)) return "账号或密码不正确，请核对后重试";
  // 积分/余额不足
  if (/insufficient (points|balance)|not enough (points|balance)|balance is not enough/i.test(message)) {
    return "积分余额不足，请先充值后再操作";
  }
  // 图搜/采集额度
  if (/budget|quota|rate limit|too many requests/i.test(message)) return "当日调用额度已用完，可于次日自动恢复后再试";
  // 请求超时
  if (/timeout|timed out|took too long/i.test(message)) return "请求超时，请稍后重试";
  // 网络异常
  if (/failed to fetch|network (error|request failed)|load failed|net::|offline/i.test(message)) {
    return "网络连接异常，请检查网络后重试";
  }
  // 上游/服务商接口失败
  if (/provider request failed|upstream (error|request failed)|bad gateway/i.test(message)) {
    return "服务商接口请求失败，请稍后重试";
  }
  // 数据校验/结构不一致（Pydantic schema 错误，如 extra_forbidden / 字段缺失）。
  // 必须放在权限判断之前：否则报错文本里的 "extra_forbidden" 会被 /forbidden/ 误判成“没有权限”。
  if (/validation error|\[type=|extra_forbidden|extra inputs are not permitted|field required|input_value=/i.test(message)) {
    return "服务端返回的数据结构与当前版本不一致，请刷新页面重试或联系管理员确认表结构";
  }
  // 权限不足（用词边界 \bforbidden\b，避免误匹配 Pydantic 的 extra_forbidden）
  if (/\bforbidden\b|permission denied|no permission|not authorized|insufficient permission|permission required/i.test(message)) {
    return "没有权限执行此操作，请确认账号权限后重试";
  }
  // 后端已经用中文把原因说清楚了（典型是 temu 那层包装的
  // 「Temu 拒绝了这次提交：The requested content does not exist or has been deleted（错误码 2000000）」），
  // 就原样返回，别被下面按英文关键词做的通用映射盖掉 —— 一盖掉，用户只剩
  // 「请求的内容不存在或已被删除」这一句，既看不到上游原话也看不到错误码，无从下手。
  if (/[\u4e00-\u9fa5]/.test(message) && /not found|does not exist/i.test(message)) return message;
  // 内容不存在
  if (/not found|does not exist/i.test(message)) return "请求的内容不存在或已被删除";
  // 服务器繁忙
  if (/internal server error|unexpected error|server error|service unavailable/i.test(message)) {
    return "服务器繁忙，请稍后重试";
  }
  // 核价图搜相关业务文案
  if (message.includes("no retained")) return "当前没有已保留的 SKC，无法创建货源图搜任务。";
  if (message.includes("select at least")) return "请先在图搜结果中选择至少一个候选货源后再完成入库。";
  // 其它「xxx is required」类必填错误：给一句人话，别落通用兜底
  if (/\bis required\b/i.test(message)) return "必填信息没填完整，请检查后再试";
  // 已是中文（含中文）→ 原样返回
  if (/[\u4e00-\u9fa5]/.test(message)) return message;
  // 其余英文 → 通用中文兜底
  return "操作失败，请稍后重试";
}

const REQUEST_TIMEOUT_MS = 30_000;

/** 本地后端失联/恢复广播（杀软杀子进程、后端崩溃时前端改展示提示页而非白屏）。 */
export const BACKEND_OFFLINE_EVENT = "mainpg:backend-offline";
export const BACKEND_ONLINE_EVENT = "mainpg:backend-online";

/**
 * 失联确认窗口：只有「持续失败」超过该时长才判定掉线并弹整屏遮罩。
 *
 * 单次网络层失败不足以判死。开发态 vite 代理在依赖预构建/重编译瞬间会拒连；
 * 页面切换、组件卸载主动 abort 后紧邻的重发也会命中；后端重启的第一秒同样是拒连。
 * 这类瞬时抖动以前会立刻弹整屏「本地服务掉线了」——用户观感就是「界面还开着却
 * 突然掉线」（2026-10-16 实测排查）。
 *
 * 2026-10-21 由 6 秒放宽到 20 秒：批量处理时后端 CPU 打满（实测 MainPG 单进程
 * 47%+），浏览器侧请求可能连续超时/被拒好几秒；6 秒窗口会把「忙」误判成「死」。
 * 真实后端挂掉时窗口内不会有任何请求成功，窗口到期后照常弹出，仍能及时自救。
 */
const BACKEND_OFFLINE_CONFIRM_MS = 20_000;
/** 有处理任务在跑时的失联确认窗口：再放宽一倍，避免把「满载」误判成「掉线」。 */
const BACKEND_OFFLINE_CONFIRM_BUSY_MS = 45_000;

/** 当前该用多长的确认窗口（读取运行中任务登记表，纯内存、无副作用）。 */
function offlineConfirmWindowMs(): number {
  try {
    return hasRunningTask() ? BACKEND_OFFLINE_CONFIRM_BUSY_MS : BACKEND_OFFLINE_CONFIRM_MS;
  } catch {
    return BACKEND_OFFLINE_CONFIRM_MS;
  }
}

/** 首次失败时刻；期间任意一次成功响应即清零（见 notifyBackendOnline）。 */
let offlineSince: number | null = null;
/** 是否已真正广播过离线事件（用于决定恢复时是否需要广播 online）。 */
let offlineNotified = false;
let offlineConfirmTimer: number | null = null;

function notifyBackendOffline(): void {
  if (offlineSince !== null) return;
  offlineSince = Date.now();
  offlineConfirmTimer = window.setTimeout(() => {
    offlineConfirmTimer = null;
    if (offlineSince === null || offlineNotified) return;
    offlineNotified = true;
    window.dispatchEvent(new CustomEvent(BACKEND_OFFLINE_EVENT));
  }, offlineConfirmWindowMs());
}

/** 复位失联确认状态，但不广播恢复事件。
 *
 * 供「探活」使用：BackendOfflineNotice 的 probeHealth 走的是裸 fetch，不经过
 * httpJson，因此拿不到 notifyBackendOnline 里的复位。若不复位，「点一次重新连接
 * 成功」会让状态机永远停在「已通知离线」—— 之后真的掉线时 notifyBackendOffline
 * 会直接 return，用户再也看不到掉线提示（2026-10-16 复查发现的漏报路径）。
 * 只清状态、不广播：调用方自己知道该怎么收拾 UI。
 */
export function resetBackendOfflineState(): void {
  offlineSince = null;
  offlineNotified = false;
  if (offlineConfirmTimer !== null) {
    window.clearTimeout(offlineConfirmTimer);
    offlineConfirmTimer = null;
  }
}

function notifyBackendOnline(): void {
  const wasNotified = offlineNotified;
  resetBackendOfflineState();
  // 从未广播过离线 → 无需广播恢复（避免每个成功请求都空跑一次事件分发）。
  if (!wasNotified) return;
  window.dispatchEvent(new CustomEvent(BACKEND_ONLINE_EVENT));
}

/**
 * 供**其它传输层**复用：这次请求拿到了后端响应（无论 2xx/4xx/5xx）。
 *
 * 失联状态机原先只有一个复位入口（httpJson），而产品处理模块自带一份独立的
 * fetch 封装、httpBlob 成功也不复位 —— 于是「6 秒内没有任何 httpJson 成功」
 * 会被当成「持续失联」，一次瞬时抖动就能弹整屏遮罩（2026-10-19 排查结论）。
 */
export function noteBackendReachable(): void {
  notifyBackendOnline();
}

/**
 * 供其它传输层复用：这次请求在**网络层**失败（连接被拒 / 进程没了）。
 * 只应在 `TypeError` 这类「连请求都没发出去」的情况下调用，超时不算。
 */
export function noteBackendUnreachable(): void {
  notifyBackendOffline();
}

async function fetchWithTimeout(
  url: string,
  init: RequestInit,
  timeoutMs: number = REQUEST_TIMEOUT_MS,
  externalSignal?: AbortSignal,
): Promise<Response> {
  const controller = new AbortController();
  const timeoutId = window.setTimeout(() => controller.abort(), timeoutMs);
  const signal = externalSignal
    ? AbortSignal.any([controller.signal, externalSignal])
    : controller.signal;
  try {
    return await fetch(url, { ...init, signal });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") {
      // 外部主动中止（切换会话等）原样抛出，由调用方识别；超时中止转成超时文案。
      if (externalSignal?.aborted) throw error;
      throw new Error("请求超时，请稍后重试");
    }
    // TypeError = fetch 网络层失败（连接被拒/本地后端挂了/被杀软拦了），
    // 转成友好文案并广播失联事件，由 BackendOfflineNotice 展示提示页。
    if (error instanceof TypeError) {
      notifyBackendOffline();
      throw new Error("本地服务无响应，请检查 MainPG 后台组件是否被杀毒软件拦截");
    }
    throw error;
  } finally {
    window.clearTimeout(timeoutId);
  }
}

/**
 * 是否为「网关/代理替后端回的不可达响应」。
 *
 * 这个假象**只在开发态存在**：页面在 5173、API 在 8010，后端挂掉时 vite 代理会替它
 * 回 **500 text/plain**，浏览器拿到的是正常 HTTP 响应而不是网络层失败 —— 若按
 * 「有响应 = 后端还活着」处理，失联遮罩永远不弹。
 *
 * ⚠️ 必须再看一眼响应体：FastAPI 未捕获异常的默认响应就是纯文本 `Internal Server Error`
 * （同样是 5xx + text/plain），那是**后端活着但崩了**，绝不能被当成「不可达」——
 * 否则真实错误会被「请检查杀毒软件」这条文案盖住（2026-10-08 实际踩到过一次）。
 *
 * 打包版页面与 API 同源（8010），后端挂掉表现为连接被拒（TypeError），本就走另一条
 * 分支；因此这里限定 DEV，生产行为保持不变。
 *
 * 2026-10-19 收紧：正文必须是 ECONNREFUSED / socket hang up 这类传输层文案（或为空）
 * 才算不可达。原先「非 JSON 的 5xx 一律算」，把后端自己回的纯文本 500 也当成了掉线。
 */
const PROXY_ERROR_HINT = /ECONN|ENOTFOUND|EAI_AGAIN|socket hang up|proxy error|fetch failed/i;

function isBackendUnreachable(response: Response, bodyText = ""): boolean {
  if (!import.meta.env.DEV) return false;
  if (![500, 502, 503, 504].includes(response.status)) return false;
  if ((response.headers.get("content-type") ?? "").includes("application/json")) return false;
  const body = bodyText.trim();
  // 空正文多半也是代理直接掐断（uvicorn 自己的未捕获 500 会回 "Internal Server Error"，
  // 那个说明后端进程还活着，不算失联）。
  if (!body) return true;
  if (body === "Internal Server Error") return false;
  return PROXY_ERROR_HINT.test(body);
}

export async function httpJson<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const headers: Record<string, string> = { "content-type": "application/json" };
  const token = authToken(options.token);
  if (token) headers.authorization = `Bearer ${token}`;

  const response = await fetchWithTimeout(
    `${apiBaseUrl()}${path}`,
    {
      method: options.method ?? "GET",
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
    },
    options.timeoutMs,
    options.signal,
  );

  const contentType = response.headers.get("content-type") ?? "";
  let payload: any = {};
  let rawText = "";
  if (contentType.includes("application/json")) {
    payload = await response.json().catch(() => ({}));
  } else if (!response.ok) {
    // 非 JSON 错误响应（网关 200 html / 拦截页 / 后端纯文本 500）：把文本作为 detail 透出，
    // 避免静默解析成空对象把真实失败吞掉。文本同时用于判定是不是「代理替后端作答」。
    rawText = await response.text().catch(() => "");
    payload = { detail: rawText || `请求失败 (HTTP ${response.status})` };
  }

  // 拿到后端自身的响应（含 4xx/5xx JSON）→ 进程还活着，恢复在线状态；
  // 只有「代理替后端作答」的 5xx 才判不可达，见 isBackendUnreachable。
  const backendUnreachable = isBackendUnreachable(response, rawText);
  if (backendUnreachable) {
    notifyBackendOffline();
  } else {
    notifyBackendOnline();
  }

  if (!response.ok) {
    const detail = backendUnreachable
      ? "本地服务无响应，请检查 MainPG 后台组件是否被杀毒软件拦截"
      : detailFromPayload(payload, response.status);
    if (isSessionExpired(response, detail)) notifySessionExpired(detail);
    const error = new Error(toUserMessage(detail)) as Error & { section?: string };
    // 后端在 detail 里带了「该去哪个区块改」（发布页据此给一个「去改」按钮）。
    // detailFromPayload 只取 message，这里单独取一次 section —— 不给公共返回类型加字段，
    // 免得所有调用方都被迫处理一个只有发布页用得上的东西。
    const section = (payload as { detail?: { section?: unknown } } | null)?.detail?.section;
    if (typeof section === "string" && section) error.section = section;
    throw error;
  }

  return payload as T;
}

/**
 * 媒体资源地址里的 `expires` / `signature` 只活 ~2 小时（后端 `_preview_url()` 签的）。
 *
 * 草稿库、发布页表单会把当时的地址原样存下来，过几小时再拿它读图必然 404 ——
 * 记录还在、文件也在，纯粹是签名过期，用户却只看到「请求的内容不存在或已被删除」，
 * 重传图也只能好两小时。
 *
 * httpBlob 自带 `Authorization`，后端对「不带签名 + 已登录」的请求直接放行，
 * 所以这里把过期签名剥掉，只留路径和 workspace_id。
 * **保留 workspace_id**：图片是按工作区目录存的，后端要靠它定位。
 */
function stripMediaSignature(path: string): string {
  if (!/\/(?:media-assets|preview\/assets)\/[^/]+\/content(?:[?#]|$)/.test(path)) return path;
  if (!/[?&]signature=/.test(path)) return path;
  try {
    const url = new URL(path, window.location.origin);
    url.searchParams.delete("signature");
    url.searchParams.delete("expires");
    return `${url.pathname}${url.search}`;
  } catch {
    // 解析不了就原样发：让后端按签名分支给出真实结果，别在这里吞错
    return path;
  }
}

export async function httpBlob(path: string, options: RequestOptions = {}): Promise<Blob> {
  const headers: Record<string, string> = {};
  const token = authToken(options.token);
  if (token) headers.authorization = `Bearer ${token}`;

  // 绝对地址直接用：有些调用方（缩略图）拿到的是 `http://127.0.0.1:8010/api/...`
  // 这种指回本地后端的完整地址，再拼一次 apiBaseUrl 会变成
  // `http://127.0.0.1:8010http://127.0.0.1:8010/api/...`。
  const target = stripMediaSignature(path);
  const url = /^https?:\/\//i.test(target) ? target : `${apiBaseUrl()}${target}`;
  const response = await fetchWithTimeout(
    url,
    {
      method: options.method ?? "GET",
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
    },
    options.timeoutMs,
    options.signal,
  );

  if (!response.ok) {
    const detail = await response.text().catch(() => "请求失败");
    // 代理替后端回的 5xx（非 JSON）同样是「后端不可达」，不能只当普通失败；
    // 但后端自身未捕获的 500（纯文本 "Internal Server Error"）不算。
    if (isBackendUnreachable(response, detail)) notifyBackendOffline();
    else noteBackendReachable();
    if (isSessionExpired(response, detail)) notifySessionExpired(detail);
    // 404 把请求路径带上：不然「请求的内容不存在或已被删除」完全看不出是哪个资源没的
    // （草稿图 / 素材 / 商品 / 路由写错，四种情况文案一模一样）。
    const brief = response.status === 404 ? `（${path}）` : "";
    throw new Error(toUserMessage(detail || "请求失败") + brief);
  }

  const blob = await response.blob();
  // 二进制（图片 / 视频 / 导出包）下载成功同样是「后端活着」的铁证。
  noteBackendReachable();
  return blob;
}

/**
 * 从错误响应体里取出给用户看的文本。
 *
 * 后端有两种写法：字符串 detail，以及 `{"code": "...", "message": "中文提示"}` 这种对象
 * detail（采集服务不可用、候选不可确认入库等）。以前只认字符串，对象会被丢掉，用户看到
 * 的是「请求失败 (HTTP 503)」——后端写好的那句中文反而看不到。
 */
function detailFromPayload(payload: unknown, status: number): string {
  const detail = (payload as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string" && detail.trim()) return detail;
  if (detail && typeof detail === "object") {
    const message = (detail as { message?: unknown }).message;
    if (typeof message === "string" && message.trim()) return message;
  }
  return `请求失败 (HTTP ${status})`;
}
