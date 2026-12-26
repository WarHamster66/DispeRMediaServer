# Open the loopback dashboard through an existing trusted SSH connection.
param(
    [Parameter(Position=0)][ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9._@-]*$')][string]$Server = "mediasrv",
    [ValidateRange(1,65535)][int]$Port = 8787
)
Write-Host "Request /panel in Telegram first. Open http://127.0.0.1:$Port in your browser."
Write-Host "Keep this window open. Press Ctrl+C to disconnect."
ssh -N -T -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o StrictHostKeyChecking=yes -L "127.0.0.1:${Port}:127.0.0.1:${Port}" $Server
