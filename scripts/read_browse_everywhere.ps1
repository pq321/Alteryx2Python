[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$InstallBin,
    [Parameter(Mandatory)][string]$Cache,
    [Parameter(Mandatory)][string]$RequestFile,
    [Parameter(Mandatory)][string]$OutputFile
)

$ErrorActionPreference = 'Stop'
$InstallBin = (Resolve-Path -LiteralPath $InstallBin).Path
$Cache = (Resolve-Path -LiteralPath $Cache).Path
$format = switch ([IO.Path]::GetExtension($Cache).ToLowerInvariant()) {
    '.yxbe' { 'yxbe' }
    '.yxbe2' { 'yxbe2' }
    default { throw 'Expected a Designer .yxbe or .yxbe2 cache.' }
}
$env:PATH = "$InstallBin;$env:PATH"
[void][Reflection.Assembly]::LoadFrom((Join-Path $InstallBin 'SrcUtils_DotNet.dll'))
$countOptions = '<FormatSpecificOptions><ReturnHitLimit>True</ReturnHitLimit></FormatSpecificOptions>'
$results = @(
    foreach ($checkpoint in (Get-Content -LiteralPath $RequestFile -Raw -Encoding UTF8 | ConvertFrom-Json)) {
        $reader = $null
        $counter = $null
        $result = @{ node_id = $checkpoint.node_id; anchor = $checkpoint.anchor; status = 'incomplete' }
        try {
            $address = "$Cache|$($checkpoint.node_id)$($checkpoint.anchor)"
            $reader = [SrcUtils_DotNet.DataWrapC]::new($address, '', $format)
            $fields = @(
                for ($index = 0; $index -lt $reader.GetNumFields(); $index++) {
                    $field = $reader.GetFieldInfo($index)
                    @{ name = $field.strFieldName; type = $field.ft.ToString().Substring(5)
                       size = $field.nSize; scale = $field.nScale; source = $field.strSource
                       description = $field.strDescription }
                }
            )
            $result.schema = $fields
            $unsupported = @($fields | Where-Object { $_.type -cnotmatch '^(Bool|Byte|Int16|Int32|Int64|String|WString|V_String|V_WString)$' })
            if ($unsupported.Count) { throw "Exact value extraction is unverified for $($unsupported[0].type)." }
            $counter = [SrcUtils_DotNet.DataWrapC]::new($address, $countOptions, $format)
            if (-not $counter.GetNextRecord()) { throw 'Native anchor row total is unavailable.' }
            $result.total_rows = $counter.GetFieldAsInt64(0)
            $result.stored_rows = $reader.GetNumRecords()
            $rows = [Collections.Generic.List[object]]::new()
            $possiblyTruncated = $false
            while ($reader.GetNextRecord()) {
                $row = [object[]]::new($fields.Count)
                for ($index = 0; $index -lt $fields.Count; $index++) {
                    if ($reader.IsFieldNull($index)) { continue }
                    switch -Regex ($fields[$index].type) {
                        '^Bool$' { $row[$index] = $reader.GetFieldAsInt64($index) -ne 0 }
                        '^(Byte|Int16|Int32|Int64)$' { $row[$index] = $reader.GetFieldAsInt64($index) }
                        '^(String|WString|V_String|V_WString)$' {
                            $value = $reader.GetFieldAsString($index)
                            if ($value.Length -ge 254 -and $value.EndsWith('...')) {
                                $possiblyTruncated = $true
                            }
                            $row[$index] = $value
                        }
                        default { throw "Exact value extraction is unverified for $($fields[$index].type)." }
                    }
                }
                $rows.Add($row)
            }
            if ($rows.Count -ne $result.total_rows -or $rows.Count -ne $result.stored_rows) {
                throw 'The cache contains fewer rows than the native anchor produced.'
            }
            if ($possiblyTruncated) { throw 'Designer display rules identify potentially truncated text.' }
            $result.rows = $rows.ToArray()
            $result.status = 'readable'
        } catch {
            $result.reason = $_.Exception.GetBaseException().Message
        } finally {
            if ($counter) { $counter.Dispose() }
            if ($reader) { $reader.Dispose() }
        }
        $result
    }
)
ConvertTo-Json -InputObject $results -Depth 8 | Set-Content -LiteralPath $OutputFile -Encoding UTF8
