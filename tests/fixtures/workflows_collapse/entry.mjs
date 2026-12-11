// Browser-side entry bundled by esbuild: the real WorkflowsView plus the
// runtime pieces the harness needs to mount and drive it.
export { default as React, act } from 'react';
export { createRoot } from 'react-dom/client';
export { QueryClient, QueryClientProvider } from '@tanstack/react-query';
export { CommandProvider } from '../../../frontend/src/commands.tsx';
export { WorkflowsView } from '../../../frontend/src/components/Workflows.tsx';
