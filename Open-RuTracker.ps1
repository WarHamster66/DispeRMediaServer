# Run in a PowerShell window on the computer where you want to open the viewer.
param([ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9._@-]*$')][string]$Server = "mediasrv")

$ErrorActionPreference = 'Stop'
$options = @('-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=8', '-o', 'ServerAliveInterval=30')
$remoteHome = ssh @options -T $Server 'pwd'
if ($LASTEXITCODE -ne 0 -or $remoteHome -notmatch '^/[A-Za-z0-9_./-]+$') {
    throw 'Unable to determine the home directory of your SSH account.'
}
$forward = "127.0.0.1:8789:$remoteHome/.local/state/dispermedia/rt/view.sock"
Write-Host 'Open the address printed below. Enter the temporary password only in the viewer.'
Write-Host 'Send /rtbrowser and a title to your own bot. Leave this window open. Ctrl+C to stop.'
ssh @options -tt -o ExitOnForwardFailure=yes -L $forward $Server 'cd ~/DispeRMediaServer && exec venv/bin/python -B -m services.rt_window'
