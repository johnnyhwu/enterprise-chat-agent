import { useEffect } from "react";
import { KeyRound, Loader2, RefreshCw } from "lucide-react";
import { DEV_IDENTITIES, devIdentitiesEnabled } from "@/api/client";
import { matchGlobalShortcut } from "@/lib/keys";
import { getState, isBusy, useStore } from "@/store/store";
import { bootstrap, cancelTurn, newConversation, switchIdentity, toggleSidebar } from "@/store/actions";
import { ArtifactsDrawer } from "./components/ArtifactsDrawer";
import { CanvasModal } from "./components/CanvasModal";
import { ChatView } from "./components/chat/ChatView";
import { Sidebar } from "./components/Sidebar";
import { TopBar } from "./components/TopBar";
import { Toasts } from "./components/ui/Toasts";

function AuthGate({ error }: { error: string }) {
  return (
    <div className="flex h-full items-center justify-center p-6">
      <div className="card w-full max-w-sm p-6 text-center">
        <KeyRound className="mx-auto h-8 w-8 text-subtle" />
        <h1 className="mt-3 text-[16px] font-semibold text-fg">Unable to sign in</h1>
        <p className="mt-1 text-sm text-subtle">{error}</p>
        <button type="button" className="btn btn-primary mt-4 w-full" onClick={() => void bootstrap()}>
          <RefreshCw className="h-3.5 w-3.5" /> Retry
        </button>
        {devIdentitiesEnabled && (
          <div className="mt-4 border-t border-line pt-4">
            <div className="mb-2 text-2xs font-medium uppercase tracking-wide text-subtle">Dev identities</div>
            <div className="flex flex-col gap-1.5">
              {DEV_IDENTITIES.map((d) => (
                <button key={d.token} type="button" className="btn btn-outline" onClick={() => void switchIdentity(d.token)}>
                  {d.name} · {d.title}
                </button>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

export default function App() {
  const me = useStore((s) => s.me);
  const authError = useStore((s) => s.authError);

  useEffect(() => {
    void bootstrap();
    const onKey = (e: KeyboardEvent) => {
      const action = matchGlobalShortcut(e);
      if (!action) return;
      if (action === "new_chat") {
        e.preventDefault();
        newConversation();
        requestAnimationFrame(() =>
          document.querySelector<HTMLTextAreaElement>('textarea[aria-label="Message"]')?.focus(),
        );
      } else if (action === "toggle_sidebar") {
        e.preventDefault();
        toggleSidebar();
      } else if (action === "search") {
        // ⌘K / Ctrl+K: jump to conversation search (opening the sidebar if needed) and select existing query.
        e.preventDefault();
        if (!getState().sidebarOpen) toggleSidebar();
        requestAnimationFrame(() => {
          const el = document.getElementById("sidebar-search") as HTMLInputElement | null;
          if (el) {
            el.focus();
            el.select();
          }
        });
      } else if (action === "stop") {
        const st = getState();
        const sid = st.activeSid;
        const activeSession = sid ? st.sessions.find((s) => s.id === sid) : undefined;
        if (sid && isBusy(activeSession)) {
          e.preventDefault();
          void cancelTurn(sid);
        }
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, []);

  if (authError) return <AuthGate error={authError} />;
  if (!me) {
    return (
      <div className="flex h-full items-center justify-center text-subtle">
        <Loader2 className="h-5 w-5 animate-spin" />
      </div>
    );
  }
  return (
    <div className="flex h-full overflow-hidden">
      <Sidebar />
      <main className="flex min-w-0 flex-1 flex-col">
        <TopBar />
        <ChatView />
      </main>
      <ArtifactsDrawer />
      <CanvasModal />
      <Toasts />
    </div>
  );
}
