'use strict'
const { contextBridge, ipcRenderer } = require('electron')
const invoke = (name, ...args) => ipcRenderer.invoke('ruocun:' + name, ...args)
contextBridge.exposeInMainWorld('ruocunWindow', {
  minimize: () => ipcRenderer.send('ruocun:window', 'minimize'),
  toggleMaximize: () => ipcRenderer.send('ruocun:window', 'toggleMaximize'),
  close: () => ipcRenderer.send('ruocun:window', 'close'),
  onMaximized: (notify) => {
    const listener = (_, maximized) => notify(maximized)
    ipcRenderer.on('ruocun:maximized', listener)
    ipcRenderer.send('ruocun:window', 'state')
    return () => ipcRenderer.removeListener('ruocun:maximized', listener)
  },
  onClosing: (onConfirm) => {
    const listener = (_, id, unresolved, canRelease) => onConfirm(id, unresolved, canRelease)
    ipcRenderer.on('ruocun:confirm-stop', listener)
    return () => ipcRenderer.removeListener('ruocun:confirm-stop', listener)
  },
  respondClosing: (id, stop) => ipcRenderer.send('ruocun:close-choice', id, stop),
  projects: () => invoke('projects'),
  sandbox: (cwd, enabled) => invoke('sandbox', cwd, enabled),
  choose: () => invoke('choose'),
  history: (cwd, id) => invoke('history', cwd, id),
  progress: (cwd, id, inputIds) => invoke('progress', cwd, id, inputIds),
  open: (cwd, id, firstId, learning) => invoke('open', cwd, id, firstId, learning),
  snapshot: () => invoke('snapshot'),
  messages: (before) => invoke('messages', before),
  command: (data) => invoke('command', data),
  changes: () => invoke('changes'),
})
