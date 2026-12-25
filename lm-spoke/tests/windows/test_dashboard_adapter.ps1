#Requires -Version 5.1
# Focused PowerShell regressions for the dashboard adapter selection fix (#319).
# Tests that Select-SimAdapter dispatches correctly based on resolved sim_phy,
# covering: wired USB, wireless, missing USB with Wi-Fi present, and management-only.

BeforeAll {
    . "$PSScriptRoot/../../clients/windows/common.ps1"
}

Describe 'Dashboard adapter selection (issue #319)' {

    Context 'Wired USB client' {
        It 'Select-SimAdapter returns an ethernet adapter when sim_phy is ethernet' {
            # Simulate a wired-only environment by mocking adapter discovery
            Mock Get-NetAdapter {
                @(
                    [PSCustomObject]@{ Name='Ethernet0'; InterfaceDescription='Realtek USB GbE'; Status='Up'; InterfaceIndex=12 }
                )
            }
            $result = Select-SimAdapter -Media 'ethernet'
            $result | Should -Not -BeNullOrEmpty
            $result.Name | Should -Be 'Ethernet0'
        }
    }

    Context 'Wireless client' {
        It 'Select-SimAdapter returns a wireless adapter when sim_phy is wireless' {
            Mock Get-NetAdapter {
                @(
                    [PSCustomObject]@{ Name='Wi-Fi'; InterfaceDescription='Intel Wireless-AC'; Status='Up'; InterfaceIndex=5 }
                )
            }
            $result = Select-SimAdapter -Media 'wireless'
            $result | Should -Not -BeNullOrEmpty
            $result.Name | Should -Be 'Wi-Fi'
        }
    }

    Context 'Missing USB with Wi-Fi present' {
        It 'Select-SimAdapter returns null when sim_phy is ethernet but only Wi-Fi exists' {
            Mock Get-NetAdapter {
                @(
                    [PSCustomObject]@{ Name='Wi-Fi'; InterfaceDescription='Intel Wireless-AC'; Status='Up'; InterfaceIndex=5 }
                )
            }
            $result = Select-SimAdapter -Media 'ethernet'
            $result | Should -BeNullOrEmpty
        }
    }

    Context 'Management-only (no sim hardware)' {
        It 'Select-SimAdapter returns null when sim_phy is unknown' {
            Mock Get-NetAdapter {
                @(
                    [PSCustomObject]@{ Name='Ethernet0'; InterfaceDescription='Management NIC'; Status='Up'; InterfaceIndex=1 }
                )
            }
            $result = Select-SimAdapter -Media 'unknown'
            $result | Should -BeNullOrEmpty
        }
    }
}
