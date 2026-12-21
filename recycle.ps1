param([Parameter(Mandatory)][string]$Target)
$ErrorActionPreference = 'Stop'
$directory = Get-Item -LiteralPath $Target -Force
if (-not $directory.PSIsContainer -or $directory.FullName -ne $Target -or
    $directory.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint) -or
    $directory.Parent.Name -ne 'worktrees' -or $directory.Name -notmatch '^[0-9a-f]{12}$' -or
    -not (Test-Path -LiteralPath (Join-Path $Target '.git') -PathType Leaf)) {
    throw 'Unexpected worktree path.'
}
if ([System.IO.DriveInfo]::new($directory.Root.Name).DriveType -ne 'Fixed') {
    throw 'A local fixed drive with Recycle Bin support is required.'
}
Add-Type -AssemblyName Microsoft.VisualBasic
[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory(
    $directory.FullName,
    [Microsoft.VisualBasic.FileIO.UIOption]::OnlyErrorDialogs,
    [Microsoft.VisualBasic.FileIO.RecycleOption]::SendToRecycleBin,
    [Microsoft.VisualBasic.FileIO.UICancelOption]::ThrowException)
if (Test-Path -LiteralPath $Target) { throw 'Recycling did not complete.' }
