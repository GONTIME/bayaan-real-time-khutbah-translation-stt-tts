import { StrictMode, Suspense, lazy } from "react";
import { createRoot } from "react-dom/client";
import { isAuthenticated } from "./auth";
import { AppErrorBoundary } from "./components/AppErrorBoundary";

// Stage 3 (M3): Route-level code splitting so worshippers on /r/<code> never
// download the 2,300-line operator Dashboard or ProjectorView chunks.
const RoomPage = lazy(() => import("./App"));
const Dashboard = lazy(() => import("./Dashboard"));
const ProjectorView = lazy(() => import("./ProjectorView"));
const LoginPage = lazy(() => import("./LoginPage"));

// PWA service worker (§191): offline shell; /api and /ws bypass the cache.
if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js").catch(() => {
      /* SW is a progressive enhancement - the app works without it */
    });
  });
}

// Router:
// /login -> Operator sign-in page
// /r/<CODE> -> Worshipper mobile PWA (§191)
// /projector/<CODE> -> Mosque wall projector screen
// Everything else (/ , /dashboard, /admin, /operator) -> Unified Mosque Operator Dashboard
const path = location.pathname;
let Page = Dashboard;
if (path.startsWith("/login")) {
  Page = LoginPage;
} else if (path.startsWith("/r/")) {
  Page = RoomPage;
} else if (path.startsWith("/projector")) {
  Page = ProjectorView;
} else {
  // Guard the Mosque Operations Cockpit
  if (!isAuthenticated()) {
    if (path !== "/login") {
      window.history.replaceState(null, "", "/login");
    }
    Page = LoginPage;
  } else {
    Page = Dashboard;
  }
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <AppErrorBoundary>
      <Suspense fallback={<div style={{ padding: "2rem", textAlign: "center" }}>Loading Bayaan…</div>}>
        <Page />
      </Suspense>
    </AppErrorBoundary>
  </StrictMode>
);
