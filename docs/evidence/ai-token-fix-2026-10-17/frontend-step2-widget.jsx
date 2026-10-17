import React from 'react';
import { createRoot } from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import { AuthProvider } from '../../../frontend-react/src/contexts/AuthContext.jsx';
import { ChannelProvider } from '../../../frontend-react/src/contexts/ChannelContext.jsx';
import { ToastProvider } from '../../../frontend-react/src/components/Toast.jsx';
import Widget from '../../../frontend-react/src/components/AiAssistantWidget.jsx';
createRoot(document.getElementById('root')).render(<BrowserRouter><AuthProvider><ChannelProvider><ToastProvider><Widget /></ToastProvider></ChannelProvider></AuthProvider></BrowserRouter>);
