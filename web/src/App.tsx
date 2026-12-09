/**
 * App — top-level router.
 *
 * Three views are eager, because they are where a session starts: Run (the
 * business output), History (its receipts) and Chat (the conversation).
 *
 * Everything else is a secondary surface reached from the sidebar, so each one
 * is a `React.lazy` chunk. The shell used to ship every page in one 1.88 MB
 * bundle — the dashboard's charts, the marketplace grid and the trace viewer
 * were most of it, and none of them is on the launch path. (The previous
 * comment here claimed these pages' imports had been removed; nothing had, so
 * the comment now describes the code instead of an intention.)
 *
 * Each lazy route gets its own Suspense boundary *inside* the layout, not one
 * boundary around the router: a single outer boundary would unmount the
 * sidebar and topbar while a page chunk loads, which reads as a full-app
 * blink. Here only the page slot is pending.
 *
 * The legacy URLs stay mounted deliberately: the sidebar still links to
 * /today, /tools, /loop, /projects and /trace/:projectId. Bare /trace and
 * /settings redirect — settings now lives in the sidebar's drawer, and /trace
 * without a project has nothing to show.
 */
import React, { Suspense, useEffect } from 'react';
import { Routes, Route, Navigate } from 'react-router-dom';
import Run from './pages/Run';
import History from './pages/History';

import AppLayout from './components/AppLayout';
import Chat from './pages/Chat';
import ApprovalPrompt from './components/ApprovalPrompt';
import { connectWebSocket } from './api/client';

// Secondary surfaces: parsed on first visit, not on launch. A chunk served
// from the local sidecar resolves in a frame or two, so the fallback is
// layout-neutral on purpose — no spinner flash on a fast disk.
const Today = React.lazy(() => import('./pages/Today'));
const ProjectPage = React.lazy(() => import('./pages/Project'));
const Loop = React.lazy(() => import('./pages/Loop'));
const Trace = React.lazy(() => import('./pages/Trace'));
const Tools = React.lazy(() => import('./pages/Tools'));
const Marketplace = React.lazy(() => import('./pages/Marketplace'));
const Dashboard = React.lazy(() => import('./pages/Dashboard'));
const Tasks = React.lazy(() => import('./pages/Tasks'));
const Artifacts = React.lazy(() => import('./pages/Artifacts'));

const RouteFallback: React.FC = () => (
  <div
    data-testid="route-fallback"
    aria-busy="true"
    style={{ height: '100%', minHeight: 120 }}
  />
);

/** Page slot only: the shell around it keeps its layout and scroll position. */
const page = (node: React.ReactNode) => (
  <Suspense fallback={<RouteFallback />}>{node}</Suspense>
);

const App: React.FC = () => {
  useEffect(() => { connectWebSocket(); }, []);
  return (
    <Routes>
      {/* The approval prompt rides along with the layout: the gate can ask
          from any page, and the tool call is waiting for the answer. */}
      <Route element={<><AppLayout /><ApprovalPrompt /></>}>
        {/* Three primary views: Run (business output), History (receipts)
            and Settings (a drawer). Everything else lives under "Advanced"
            in the sidebar but keeps its own route. */}
        <Route path="/" element={<Navigate to="/run" replace />} />
        <Route path="/run" element={<Run />} />
        <Route path="/history" element={<History />} />
        <Route path="/chat" element={<Chat />} />
        <Route path="/chat/:sessionId" element={<Chat />} />
        <Route path="/trace" element={<Navigate to="/chat" replace />} />
        <Route path="/settings" element={<Navigate to="/chat" replace />} />
        <Route path="/today" element={page(<Today />)} />
        <Route path="/tools" element={page(<Tools />)} />
        <Route path="/tools/:tool" element={page(<Tools />)} />
        <Route path="/marketplace" element={page(<Marketplace />)} />
        <Route path="/trace/:projectId" element={page(<Trace />)} />
        <Route path="/trace/:projectId/:sessionId" element={page(<Trace />)} />
        <Route path="/projects" element={page(<ProjectPage />)} />
        <Route path="/loop" element={page(<Loop />)} />
        {/* R2: durable/background work, and the page the sidebar has always
            linked to but no route ever served. */}
        <Route path="/tasks" element={page(<Tasks />)} />
        <Route path="/dashboard" element={page(<Dashboard />)} />
        <Route path="/artifacts" element={page(<Artifacts />)} />
        <Route path="*" element={<Navigate to="/chat" replace />} />
      </Route>
    </Routes>
  );
};

export default App;
