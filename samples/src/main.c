/* Flagship firmware-style entry. It only knows fw_run(); the rest of the
 * dependency graph lives inside the GNU thin archive. */
#include <stdio.h>

int fw_run(void);

int main(void)
{
    int rc = fw_run();
    printf("FW_DEMO result=%d\n", rc);
    return 0;
}
