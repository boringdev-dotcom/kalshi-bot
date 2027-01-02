import { lazy } from 'react'
import { MotionConfig } from 'framer-motion'
import { Navigate, Route, Routes, useLocation } from 'react-router-dom'
import Layout from './components/Layout'
import Markets from './pages/Markets'

const Agent = lazy(() => import('./pages/Agent'))
const Game = lazy(() => import('./pages/Game'))
const Portfolio = lazy(() => import('./pages/Portfolio'))
const Props = lazy(() => import('./pages/Props'))
const Settings = lazy(() => import('./pages/Settings'))
const Timing = lazy(() => import('./pages/Timing'))
const SoccerBoard = lazy(() => import('./pages/soccer/SoccerBoard'))
const SoccerMatch = lazy(() => import('./pages/soccer/SoccerMatch'))

/** Old links to /brain?tab=… land on the matching Agent tab. */
function BrainRedirect() {
  const { search } = useLocation()
  return <Navigate to={`/agent${search}`} replace />
}

export default function App() {
  return (
    <MotionConfig reducedMotion="user">
      <Routes>
        <Route element={<Layout />}>
          <Route index element={<Markets />} />
          <Route path="props" element={<Props />} />
          <Route path="timing" element={<Timing />} />
          <Route path="game/:id" element={<Game />} />
          <Route path="soccer" element={<SoccerBoard />} />
          <Route path="soccer/:id" element={<SoccerMatch />} />
          <Route path="portfolio" element={<Portfolio />} />
          <Route path="agent" element={<Agent />} />
          <Route path="analytics" element={<Navigate to="/agent?tab=analytics" replace />} />
          <Route path="benchmarks" element={<Navigate to="/agent?tab=benchmarks" replace />} />
          <Route path="brain" element={<BrainRedirect />} />
          <Route path="settings" element={<Settings />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Route>
      </Routes>
    </MotionConfig>
  )
}
