# Creates Lorekeeper shortcuts on the Desktop and in the Start menu.
$root = Split-Path -Parent $PSScriptRoot
$shell = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))) {
    $lnk = $shell.CreateShortcut((Join-Path $dir 'Lorekeeper.lnk'))
    $lnk.TargetPath = Join-Path $root 'python\pythonw.exe'
    $lnk.Arguments = '"' + (Join-Path $PSScriptRoot 'lorekeeper.py') + '" --app'
    $lnk.WorkingDirectory = $root
    $lnk.Description = 'Lorekeeper - EverQuest Legends log parser'
    $lnk.Save()
}
Write-Host 'Lorekeeper shortcuts were added to your Desktop and Start menu.'
