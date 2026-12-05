import { lazy, Suspense } from "react";
import { Navigate, Route, Routes } from "react-router-dom";
import { Layout } from "./components/Layout";
import { InvariantsPage } from "./pages/InvariantsPage";
import { ProvidersPage } from "./pages/ProvidersPage";
import { SettingsPage } from "./pages/SettingsPage";
import { RunsPage } from "./pages/RunsPage";
import { ScenariosPage } from "./pages/ScenariosPage";
import { SkeletonBlock } from "./components/States";

// Recharts is only used on the Benchmark screen; load it with that screen.
const BenchmarkPage = lazy(() => import("./pages/BenchmarkPage").then((m) => ({ default: m.BenchmarkPage })));

export function App() {
  return (
    <Routes>
      <Route element={<Layout />}>
        <Route index element={<Navigate to="/scenarios" replace />} />
        <Route path="scenarios/:fault?" element={<ScenariosPage />} />
        <Route path="runs/:runId?" element={<RunsPage />} />
        <Route path="benchmark" element={
            <Suspense fallback={<SkeletonBlock />}>
              <BenchmarkPage />
            </Suspense>
          } />
        <Route path="invariants/:name?" element={<InvariantsPage />} />
        <Route path="providers" element={<ProvidersPage />} />
        <Route path="settings" element={<SettingsPage />} />
        <Route path="*" element={<Navigate to="/scenarios" replace />} />
      </Route>
    </Routes>
  );
}
