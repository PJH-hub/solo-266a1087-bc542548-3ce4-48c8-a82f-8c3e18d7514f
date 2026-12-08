/* Entry for the dedicated indirect-reference sample. */
#include <stdio.h>

int chain_top(void);

int main(void)
{
    printf("INDIRECT result=%d\n", chain_top());
    return 0;
}
