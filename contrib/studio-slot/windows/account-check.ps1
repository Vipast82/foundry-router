# account-check.ps1 (v0.181.351): is a local Windows account a standard account? Read only: it
# changes no account and no ACL, and prints no secret.
#
#   account-check.ps1 -User <name>
#
# Prints exactly one line and exits:
#   standard                      0  a local, enabled account in none of the privileged groups,
#                                    holding none of the rights below
#   admin: <group>                3  the account itself is a member of <group>
#   admin: right <name>           3  the account holds that right, itself or through a group it
#                                    carries ("admin: right <name> through <group>")
#   unknown: <reason>             4  it could not be ruled out: the account is missing, not
#                                    local or disabled ("unknown: disabled"), a group or the
#                                    rights could not be read, or a group holds a member that is
#                                    a group (a local group, a well-known group such as Everyone,
#                                    Authenticated Users, INTERACTIVE or Users, a domain group) or
#                                    a member that cannot be resolved: "unknown: <group> holds
#                                    <member>" (membership through it cannot be ruled out)
# The privileged local groups, read by their well-known SID (their names differ by language):
# Administrators S-1-5-32-544, Power Users -547, Account Operators -548, Server Operators -549,
# Print Operators -550, Backup Operators -551, Hyper-V Administrators -578, Storage Replica
# Administrators -582. A group this PC does not have (the operators groups exist only on a domain
# controller) has no members. Members are read through ADSI, with Get-LocalGroupMember when ADSI
# fails.
# The rights (read through the LSA, LsaEnumerateAccountRights, for the account itself and for
# every group it carries: Everyone, Authenticated Users, INTERACTIVE, BATCH, NETWORK and the other
# groups a sign-in adds, and every local group holding one of those or the account): SeImpersonate,
# SeBackup, SeRestore, SeDebug, SeTakeOwnership, SeLoadDriver, SeManageVolume, SeTcb,
# SeCreateToken, SeAssignPrimaryToken and SeRelabel. Any of them makes the account as strong as an
# administrator.
# install\slot.ps1 refuses -LanesUser and -StudioUser unless this says "standard" (it carries a
# copy of this file: tests keep the two the same); `foundry-slot status` prints its line for the
# lanes account, and the coordinator gives a Windows slot lane work only while it says
# "standard". Windows PowerShell 5.1 or PowerShell 7.
param([string]$User = "")
$ErrorActionPreference = "Stop"

function Out-Verdict([string]$Line, [int]$Code) {
    # one line, no control characters (names come from the system, but are printed as data)
    $clean = ($Line -replace '[\x00-\x1f\x7f]', ' ')
    if ($clean.Length -gt 300) { $clean = $clean.Substring(0, 300) }
    [Console]::Out.WriteLine($clean)
    exit $Code
}

function Get-SidName([string]$Sid) {
    try { return (New-Object Security.Principal.SecurityIdentifier $Sid).Translate([Security.Principal.NTAccount]).Value } catch { return "" }
}

function Get-AdsiMembers([string]$GroupName) {
    # each member as @{ Sid = "S-1-..." or ""; Class = "User" / "Group" / "" }
    $out = @()
    $g = [ADSI]"WinNT://./$GroupName,group"
    foreach ($m in @($g.psbase.Invoke("Members"))) {
        $sid = ""
        $cls = ""
        try {
            $b = $m.GetType().InvokeMember("objectSid", "GetProperty", $null, $m, $null)
            if ($b) { $sid = (New-Object Security.Principal.SecurityIdentifier($b, 0)).Value }
        } catch { $sid = "" }
        try { $cls = [string]$m.GetType().InvokeMember("Class", "GetProperty", $null, $m, $null) } catch { $cls = "" }
        $out += @{ Sid = $sid; Class = $cls }
    }
    return $out
}

function Get-CmdletMembers([string]$GroupSid) {
    $out = @()
    foreach ($m in @(Get-LocalGroupMember -SID $GroupSid -ErrorAction Stop -WarningAction SilentlyContinue)) {
        $sid = ""
        if ($m.SID) { $sid = [string]$m.SID.Value }
        $out += @{ Sid = $sid; Class = [string]$m.ObjectClass }
    }
    return $out
}

# a principal that is not a group and is never this local account: SYSTEM, LOCAL SERVICE,
# NETWORK SERVICE, service and virtual accounts
function Test-NotAGroup([string]$Sid) {
    if (@("S-1-5-18", "S-1-5-19", "S-1-5-20") -contains $Sid) { return $true }
    foreach ($p in "S-1-5-80-", "S-1-5-82-", "S-1-5-83-", "S-1-5-90-", "S-1-5-96-") {
        if ($Sid.StartsWith($p)) { return $true }
    }
    return $false
}

# the rights that make an account as strong as an administrator
$DangerRights = @("SeImpersonatePrivilege", "SeBackupPrivilege", "SeRestorePrivilege", "SeDebugPrivilege",
                  "SeTakeOwnershipPrivilege", "SeLoadDriverPrivilege", "SeManageVolumePrivilege",
                  "SeTcbPrivilege", "SeCreateTokenPrivilege", "SeAssignPrimaryTokenPrivilege",
                  "SeRelabelPrivilege")
# the groups a signed-in account carries (or a sign-in may add): Everyone, Authenticated Users,
# INTERACTIVE, BATCH, NETWORK, REMOTE INTERACTIVE LOGON, LOCAL, CONSOLE LOGON, Local account,
# This Organization, NTLM Authentication. Never SERVICE (S-1-5-6): only a service carries it
$CarriedSids = @("S-1-1-0", "S-1-5-11", "S-1-5-4", "S-1-5-3", "S-1-5-2", "S-1-5-14", "S-1-2-0",
                 "S-1-2-1", "S-1-5-113", "S-1-5-15", "S-1-5-64-10")

function Initialize-Lsa {
    # LsaEnumerateAccountRights through C# (Add-Type, once per process): the rights of one SID,
    # null with a reason when they cannot be read
    if ('FoundryAccountRights' -as [type]) { return }
    # no compiler warning (Windows PowerShell treats one as an error, and any text would make a
    # second line): the structs' fields are filled by the marshaller
    Add-Type -TypeDefinition @"
#pragma warning disable 169, 414, 649
using System;
using System.Runtime.InteropServices;
public static class FoundryAccountRights {
    [StructLayout(LayoutKind.Sequential)]
    private struct ObjectAttributes {
        public int Length; public IntPtr RootDirectory; public IntPtr ObjectName; public uint Attributes;
        public IntPtr SecurityDescriptor; public IntPtr SecurityQualityOfService;
    }
    [StructLayout(LayoutKind.Sequential)]
    private struct UnicodeString { public ushort Length; public ushort MaximumLength; public IntPtr Buffer; }
    [DllImport("advapi32.dll")]
    private static extern uint LsaOpenPolicy(IntPtr system, ref ObjectAttributes attributes, uint access, out IntPtr policy);
    [DllImport("advapi32.dll")]
    private static extern uint LsaEnumerateAccountRights(IntPtr policy, byte[] sid, out IntPtr rights, out uint count);
    [DllImport("advapi32.dll")]
    private static extern uint LsaFreeMemory(IntPtr buffer);
    [DllImport("advapi32.dll")]
    private static extern uint LsaClose(IntPtr policy);
    [DllImport("advapi32.dll")]
    private static extern uint LsaNtStatusToWinError(uint status);
    public static string[] Rights(string sid, ref string error) {
        System.Security.Principal.SecurityIdentifier s = new System.Security.Principal.SecurityIdentifier(sid);
        byte[] b = new byte[s.BinaryLength];
        s.GetBinaryForm(b, 0);
        ObjectAttributes oa = new ObjectAttributes();
        oa.Length = Marshal.SizeOf(typeof(ObjectAttributes));
        IntPtr policy;
        // POLICY_LOOKUP_NAMES
        uint st = LsaOpenPolicy(IntPtr.Zero, ref oa, 0x00000800, out policy);
        if (st != 0) { error = "LsaOpenPolicy: Windows error " + LsaNtStatusToWinError(st); return null; }
        try {
            IntPtr p;
            uint n;
            st = LsaEnumerateAccountRights(policy, b, out p, out n);
            // STATUS_OBJECT_NAME_NOT_FOUND: the SID holds no right
            if (st == 0xC0000034) { return new string[0]; }
            if (st != 0) { error = "LsaEnumerateAccountRights: Windows error " + LsaNtStatusToWinError(st); return null; }
            try {
                string[] list = new string[n];
                int size = Marshal.SizeOf(typeof(UnicodeString));
                for (int i = 0; i < n; i++) {
                    UnicodeString u = (UnicodeString)Marshal.PtrToStructure(new IntPtr(p.ToInt64() + (long)i * size), typeof(UnicodeString));
                    list[i] = Marshal.PtrToStringUni(u.Buffer, u.Length / 2);
                }
                return list;
            } finally { LsaFreeMemory(p); }
        } finally { LsaClose(policy); }
    }
}
"@
}

function Get-LocalGroupList {
    # every local group of this PC as @{ Sid; Name }: ADSI, else Get-LocalGroup
    $out = @()
    try {
        $pc = [ADSI]"WinNT://."
        $children = $pc.psbase.Children
        [void]$children.SchemaFilter.Add("group")
        foreach ($g in $children) {
            if ([string]$g.psbase.SchemaClassName -ne "group") { continue }
            $b = $g.psbase.Properties["objectSid"].Value
            if (-not $b) { throw "a local group without a SID" }
            $out += @{ Sid = (New-Object Security.Principal.SecurityIdentifier($b, 0)).Value; Name = [string]$g.psbase.Name }
        }
        if ($out.Count -eq 0) { throw "no local group read" }
        return $out
    } catch {
        $out = @()
        foreach ($g in @(Get-LocalGroup -ErrorAction Stop)) { $out += @{ Sid = [string]$g.SID.Value; Name = [string]$g.Name } }
        return $out
    }
}

function Get-RightsVerdict([string]$Sid) {
    # "" when the account holds none of $DangerRights; "admin: right <name>[ through <group>]";
    # "unknown: <reason>" when a group or the rights could not be read
    $base = @{}
    $base[$Sid] = $true
    foreach ($s in $CarriedSids) { $base[$s] = $true }
    $check = New-Object System.Collections.Generic.List[string]
    $check.Add($Sid)
    foreach ($s in $CarriedSids) { $check.Add($s) }
    $groups = $null
    try { $groups = @(Get-LocalGroupList) } catch { return "unknown: the local groups could not be read" }
    # a local group holds the account, or a group it carries (local groups hold no local group)
    foreach ($g in $groups) {
        $members = $null
        try { $members = @(Get-AdsiMembers $g.Name) } catch {
            try { $members = @(Get-CmdletMembers $g.Sid) } catch { $members = $null }
        }
        if ($null -eq $members) { return "unknown: the members of $($g.Name) could not be read" }
        foreach ($m in $members) {
            if ($m.Sid -and $base.ContainsKey([string]$m.Sid)) { if (-not $check.Contains($g.Sid)) { $check.Add($g.Sid) }; break }
        }
    }
    try { Initialize-Lsa } catch { return "unknown: the account rights could not be read (" + $_.Exception.Message + ")" }
    foreach ($s in $check) {
        $why = ""
        $rights = [FoundryAccountRights]::Rights($s, [ref]$why)
        $who = Get-SidName $s
        if (-not $who) { $who = $s }
        if ($null -eq $rights) { return "unknown: the rights of $who could not be read ($why)" }
        foreach ($r in $rights) {
            if ($DangerRights -contains [string]$r) {
                if ($s -eq $Sid) { return "admin: right $r" }
                return "admin: right $r through $who"
            }
        }
    }
    return ""
}

function Invoke-AccountCheck {
    try {
        if ($User -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,19}$') { Out-Verdict "unknown: '$User' is not a local account name" 4 }

        # the account: local (this PC's own accounts), enabled; its SID
        $sid = ""
        $enabled = $null
        try {
            $u = Get-LocalUser -Name $User -ErrorAction Stop
            $sid = [string]$u.SID.Value
            $enabled = [bool]$u.Enabled
        } catch {
            try {
                $a = [ADSI]"WinNT://./$User,user"
                $b = $a.psbase.Properties["objectSid"].Value
                if ($b) { $sid = (New-Object Security.Principal.SecurityIdentifier($b, 0)).Value }
                $flags = [int]$a.psbase.Properties["userFlags"].Value
                $enabled = -not ($flags -band 2)          # ADS_UF_ACCOUNTDISABLE
            } catch { $sid = "" }
        }
        if (-not $sid) { Out-Verdict "unknown: there is no local account '$User'" 4 }
        # a local account's SID is this PC's account domain plus its RID
        $machine = ""
        try {
            $admin500 = @(Get-LocalUser -ErrorAction Stop | Where-Object { $_.SID.Value -match '-500$' } | Select-Object -First 1)
            if ($admin500.Count -gt 0) { $machine = $admin500[0].SID.AccountDomainSid.Value }
        } catch { $machine = "" }
        if (-not $machine) {
            try { $machine = (New-Object Security.Principal.SecurityIdentifier $sid).AccountDomainSid.Value } catch { $machine = "" }
        }
        if (-not $sid.StartsWith("S-1-5-21-") -or -not $machine -or -not $sid.StartsWith($machine + "-")) {
            Out-Verdict "unknown: '$User' is not a local account of this PC" 4
        }
        if ($null -eq $enabled) { Out-Verdict "unknown: could not read whether '$User' is enabled" 4 }
        if (-not $enabled) { Out-Verdict "unknown: disabled" 4 }

        $groups = @("S-1-5-32-544", "S-1-5-32-547", "S-1-5-32-548", "S-1-5-32-549", "S-1-5-32-550", "S-1-5-32-551",
                    "S-1-5-32-578", "S-1-5-32-582")
        $doubt = ""
        foreach ($gsid in $groups) {
            $gfull = Get-SidName $gsid
            if (-not $gfull) {
                # this PC has no such group (the operators groups live on domain controllers);
                # Administrators always exists: not reading it is a doubt
                if ($gsid -eq "S-1-5-32-544") { Out-Verdict "unknown: the Administrators group (S-1-5-32-544) could not be read" 4 }
                continue
            }
            $gname = $gfull.Split("\")[-1]
            $members = $null
            try { $members = @(Get-AdsiMembers $gname) } catch {
                try { $members = @(Get-CmdletMembers $gsid) } catch { $members = $null }
            }
            if ($null -eq $members) { Out-Verdict "unknown: the members of $gname could not be read" 4 }
            foreach ($m in $members) {
                $msid = [string]$m.Sid
                if ($msid -and $msid -eq $sid) { Out-Verdict "admin: $gname" 3 }
                if ($doubt) { continue }
                if (-not $msid) { $doubt = "$gname holds a member that cannot be resolved"; continue }
                $mname = Get-SidName $msid
                if (-not $mname) { $doubt = "$gname holds $msid (cannot be resolved)"; continue }
                if (Test-NotAGroup $msid) { continue }
                if ($msid.StartsWith("S-1-5-21-") -and ([string]$m.Class) -match '^User$') { continue }
                # a group (local, well-known or a domain's), or a class that was not read
                $doubt = "$gname holds $mname"
            }
        }
        # the rights: one held (by the account or a group it carries) is admin, whatever doubt
        # the groups left; a read that failed is unknown
        $rv = Get-RightsVerdict $sid
        if ($rv -like "admin: *") { Out-Verdict $rv 3 }
        if ($doubt) { Out-Verdict "unknown: $doubt" 4 }
        if ($rv) { Out-Verdict $rv 4 }
        Out-Verdict "standard" 0
    } catch {
        Out-Verdict ("unknown: the check failed (" + $_.Exception.Message + ")") 4
    }
}

Invoke-AccountCheck
