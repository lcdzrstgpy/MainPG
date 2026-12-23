import { useEffect, useState } from "react";

import { WorkspaceShell } from "./layout/WorkspaceShell";
import { WorkspaceErrorBoundary } from "../shared/components/WorkspaceErrorBoundary";
import { AuthPage } from "../modules/customer/pages/AuthPage";
import { StartupUpdateGate } from "../modules/app_update/components/StartupUpdateGate";
import { RuntimeUpdateNotifier } from "../modules/app_update/components/RuntimeUpdateNotifier";
import { GlobalToast } from "../shared/components/GlobalToast";
import { BackendOfflineNotice } from "../shared/components/BackendOfflineNotice";
import { apiUrl, getAuthAccount, getAuthToken, httpJson, releaseAuthSession, saveAuthSession, toUserMessage } from "../transport/http/client";
import type { BrandLogoRect } from "../shared/brand";

type MeResponse = {
  user_id?: string;
  username?: string;
  role?: string;
  workspace_id?: string;
  workspace_code?: string;
  workspace_name?: string;
};

// 会话失效原因透传到登录页的临时键（"被顶替"等场景给用户一句明确解释）。
const LOGIN_HINT_KEY = "wh_login_hint";

// 查询仍在处理中的产品任务数（queued / running），供「关闭页面前提醒」判断。
async function fetchActiveTaskCount(): Promise<number> {
  try {
    const account = getAuthAccount<{ workspace_id?: string; workspace_code?: string }>() ?? {};
    const headers: Record<string, string> = { "X-Workspace-ID": account.workspace_id || account.workspace_code || "local" };
    const token = getAuthToken();
    if (token) headers.Authorization = `Bearer ${token}`;
    const response = await fetch(apiUrl("/api/product-processing/tasks/active-count"), { headers });
    if (!response.ok) return 0;
    const data = (await response.json().catch(() => ({}))) as { count?: unknown };
    return typeof data?.count === "number" ? data.count : 0;
  } catch {
    return 0;
  }
}

export function App() {
  const [enteredWorkspace, setEnteredWorkspace] = useState(false);
  const [playEntryAnimation, setPlayEntryAnimation] = useState(false);
  // 入场动画的起点：登录页 logo 的屏幕矩形（登录成功那一刻量一次）。
  const [entryOrigin, setEntryOrigin] = useState<BrandLogoRect | null>(null);
  // 登录页在登录成功后继续挂载 380ms，给入场动画的第一段当背景。
  const [authExiting, setAuthExiting] = useState(false);
  const [ready, setReady] = useState(false);
  const [accountRole, setAccountRole] = useState("operator");
  // 启动前置更新门：软件打开后先检查/安装新版本，通过后才进入登录或主页。
  // 更新门自身 fail-open，无检测到更新或接口异常时立即放行，不阻塞正常使用。
  const [updateGatePassed, setUpdateGatePassed] = useState(false);
  // 仍在处理中的产品任务数：用于「关闭页面前列队任务提醒」。
  const [activeTaskCount, setActiveTaskCount] = useState(0);

  useEffect(() => {
    const token = getAuthToken();
    if (!token) {
      setReady(true);
      return;
    }
    httpJson<MeResponse>("/api/customer/me")
      .then((me) => {
        setEnteredWorkspace(true);
        setAccountRole(me.role ?? "operator");
        if (me.workspace_id) {
          // 刷新本地账号缓存里的 workspace_id：草稿/历史等请求靠它做账号隔离。
          // 旧版本登录缓存里没有该字段，不更新会一直带着旧的共享工作区。
          const current = getAuthAccount<Record<string, unknown>>() ?? {};
          saveAuthSession(token, { ...current, ...me });
        }
      })
      .catch(() => {
        // 会话失效(401/过期)已由 httpJson 触发 auth:session-expired 统一清 token 回登录页；
        // 走到这里只有网络闪断 / 服务端 5xx 等瞬时错误，保留 token，仅不进工作台，
        // 避免误清会话把用户踢回登录页。
        setEnteredWorkspace(false);
      })
      .finally(() => setReady(true));
  }, []);

  // 任意接口返回登录失效（登录超时 / 远程会话缺失）时统一回到登录页，避免用户
  // 停留在工作区内反复看到报错提示。
  useEffect(() => {
    // 会话失效可能由多条链路同时派发（httpJson 判定 + 全局 fetch 拦截器），
    // 用一次性标记避免重复调用远端登出。
    let releasingSession = false;
    const onSessionExpired = (event: Event) => {
      if (releasingSession) return;
      releasingSession = true;
      const reason = (event as CustomEvent<string>).detail || "";
      if (reason) {
        try {
          sessionStorage.setItem(LOGIN_HINT_KEY, toUserMessage(reason));
        } catch {
          // sessionStorage 不可用时静默忽略，仅失去一条提示
        }
      }
      setPlayEntryAnimation(false);
      setEnteredWorkspace(false);
      // Keep the local token until the local backend has had a chance to
      // revoke the matching remote single-device session.
      void releaseAuthSession();
    };
    window.addEventListener("auth:session-expired", onSessionExpired);
    return () => window.removeEventListener("auth:session-expired", onSessionExpired);
  }, []);

  // 桌面端心跳已提前到主入口 startRuntimeHeartbeat()（见 transport/runtimeHeartbeat.ts），
  // 保证只要 JS 加载成功即上报，不依赖业务组件渲染。

  // 轮询仍在处理中的产品任务数：登录进入工作区后才轮询，供关闭提醒判断。
  useEffect(() => {
    if (!enteredWorkspace || !getAuthToken()) return;
    let stopped = false;
    const poll = async () => {
      if (stopped) return;
      const count = await fetchActiveTaskCount();
      if (!stopped) setActiveTaskCount(count);
    };
    void poll();
    const timer = window.setInterval(poll, 15_000);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [enteredWorkspace]);

  // 关闭/刷新页面前提醒：只要还有任务在处理，就弹原生确认框。
  // 用户选「离开」→ pagehide 上报 bye → 后端在确认真退出时取消任务并按 50% 结算；
  // 选「留在本页」则不关闭。刷新(新页面心跳)会在后台救回，不误取消任务。
  useEffect(() => {
    const onBeforeUnload = (event: BeforeUnloadEvent) => {
      if (activeTaskCount <= 0) return;
      event.preventDefault();
      event.returnValue = "有任务正在处理中，关闭将取消任务并按冻结积分 50% 收取费用，确定要离开吗？";
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => window.removeEventListener("beforeunload", onBeforeUnload);
  }, [activeTaskCount]);

  async function signOut() {
    await releaseAuthSession();
    setPlayEntryAnimation(false);
    setEntryOrigin(null);
    setAuthExiting(false);
    setEnteredWorkspace(false);
  }

  function enterWorkspaceAfterLogin(origin?: BrandLogoRect | null) {
    setEntryOrigin(origin ?? null);
    setPlayEntryAnimation(true);
    setEnteredWorkspace(true);
    // 登录页在下层多留一会儿：入场动画第一段是「登录页的 logo 长到屏幕中央」，
    // 它需要登录页还在下面当背景（白 logo 在深底上才看得见）；0.72s 时它已经淡到 0，再卸载。
    setAuthExiting(true);
    window.setTimeout(() => setAuthExiting(false), 720);
  }

  // 启动更新门优先于一切页面：软件打开即检查并安装新版本，未通过前不渲染登录/主页。
  if (!updateGatePassed) {
    return <StartupUpdateGate onPassed={() => setUpdateGatePassed(true)} />;
  }

  if (!ready) return null;

  return <>
    {/* 登录成功那一刻两棵树同时在：登录页留在下层淡出，工作台在上层挂载，
        入场动画的 logo 从登录页 logo 的位置起飞。 */}
    {(!enteredWorkspace || authExiting) && (
      // 登录页不挂答疑悬浮球：未登录时它只会置灰并弹「请先登录」，反而挡住表单。
      <AuthPage exiting={authExiting} onEnter={enterWorkspaceAfterLogin} />
    )}
    {enteredWorkspace && (
      // 外层兜底：WorkspaceShell 自身（页签恢复、导航）出错时至少给一句提示，
      // 而不是让整个窗口变成一片空白。
      <WorkspaceErrorBoundary resetKey="workspace" scope="工作台">
        <WorkspaceShell
          currentRole={accountRole}
          onSignOut={signOut}
          playEntryAnimation={playEntryAnimation}
          entryOrigin={entryOrigin}
          onEntryAnimationComplete={() => setPlayEntryAnimation(false)}
        />
      </WorkspaceErrorBoundary>
    )}
    <RuntimeUpdateNotifier />
    <GlobalToast />
    <BackendOfflineNotice />
  </>;
}
