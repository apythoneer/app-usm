import React from 'react'
import ReactDOM from 'react-dom/client'
import { BrowserRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Toaster } from 'react-hot-toast'
import App from './App'
import './styles/globals.css'

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 30_000,       // 30s before refetch
      refetchInterval: 60_000, // auto-refresh every 60s
      // Retry transient failures only. A 4xx is a client/contract error that will
      // never succeed on retry — retrying it just delays the error state by ~3
      // round-trips and triples the load on an endpoint that is already refusing.
      retry: (failureCount, error) => {
        const status = (error as { response?: { status?: number } })?.response?.status
        if (status && status >= 400 && status < 500) return false
        return failureCount < 2
      },
    },
  },
})

// Heavy analytics reads (multi-day history scans) are exempt from the global 60 s
// auto-refresh: their data moves slowly and the server caches them. Options set
// on the useQuery call itself still win over these.
const NO_POLL = { refetchInterval: false, staleTime: 10 * 60_000 } as const
for (const key of ['capacity-history', 'top-growers', 'fleet-trend', 'top-volume-growers']) {
  queryClient.setQueryDefaults([key], NO_POLL)
}
queryClient.setQueryDefaults(['volume-history-coverage'], { ...NO_POLL, staleTime: 60 * 60_000, retry: false })

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <App />
        <Toaster
          position="top-right"
          toastOptions={{
            style: { background: '#1d222b', color: '#e7e9ee', border: '1px solid #2f3643', fontSize: '13px' },
          }}
        />
      </BrowserRouter>
    </QueryClientProvider>
  </React.StrictMode>
)
