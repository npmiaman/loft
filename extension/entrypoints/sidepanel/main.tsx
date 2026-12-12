import React from 'react';
import ReactDOM from 'react-dom/client';
import { classifyError, setTelemetrySurface, track } from '../../lib/telemetry';
import App from './App';
import './style.css';

setTelemetrySurface('extension_panel');

window.addEventListener('error', (ev) => {
  track('unhandled_error', { source: 'error', ...classifyError(ev.error ?? ev.message) });
});
window.addEventListener('unhandledrejection', (ev) => {
  track('unhandled_error', { source: 'unhandledrejection', ...classifyError(ev.reason) });
});

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);
