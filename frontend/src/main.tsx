import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { Analytics } from '@vercel/analytics/react'
import { SpeedInsights } from '@vercel/speed-insights/react'
import './index.css'
import AppRouter from './routes.tsx'

const isVercelHost =
  typeof window !== 'undefined' && window.location.hostname.endsWith('.vercel.app')

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <AppRouter />
    {isVercelHost && <Analytics />}
    {isVercelHost && <SpeedInsights />}
  </StrictMode>,
)
