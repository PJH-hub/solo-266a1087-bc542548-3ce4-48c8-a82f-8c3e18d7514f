/* Entry for the same-basename sample: needs BOTH util objects. */
#include <stdio.h>

int util_d1(void);
int util_d2(void);

int main(void)
{
    printf("SAMENAME result=%d %d\n", util_d1(), util_d2());
    return 0;
}
