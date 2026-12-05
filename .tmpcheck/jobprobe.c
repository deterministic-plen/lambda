#include <windows.h>
#include <stdio.h>

int main(void) {
    BOOL in_job = 0;
    IsProcessInJob(GetCurrentProcess(), NULL, &in_job);
    printf("in_job=%d\n", (int)in_job);
    if (in_job) {
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION info;
        DWORD ret = 0;
        memset(&info, 0, sizeof(info));
        if (QueryInformationJobObject(NULL, JobObjectExtendedLimitInformation,
                                      &info, sizeof(info), &ret)) {
            printf("limit_flags=0x%lx affinity=0x%llx priority=%lu "
                   "active_procs=%lu\n",
                   (unsigned long)info.BasicLimitInformation.LimitFlags,
                   (unsigned long long)info.BasicLimitInformation.Affinity,
                   (unsigned long)info.BasicLimitInformation.PriorityClass,
                   (unsigned long)info.BasicLimitInformation.ActiveProcessLimit);
        }
        JOBOBJECT_CPU_RATE_CONTROL_INFORMATION cpu;
        memset(&cpu, 0, sizeof(cpu));
        if (QueryInformationJobObject(NULL, JobObjectCpuRateControlInformation,
                                      &cpu, sizeof(cpu), &ret)) {
            printf("cpu_rate_flags=0x%lx cpu_rate=%lu\n",
                   (unsigned long)cpu.ControlFlags, (unsigned long)cpu.CpuRate);
        }
    }
    DWORD_PTR mask = 0, sysmask = 0;
    GetProcessAffinityMask(GetCurrentProcess(), &mask, &sysmask);
    printf("process_affinity=0x%llx system_affinity=0x%llx procs=%lu prio=%ld\n",
           (unsigned long long)mask, (unsigned long long)sysmask,
           (unsigned long)GetActiveProcessorCount(ALL_PROCESSOR_GROUPS),
           (long)GetPriorityClass(GetCurrentProcess()));
    return 0;
}
