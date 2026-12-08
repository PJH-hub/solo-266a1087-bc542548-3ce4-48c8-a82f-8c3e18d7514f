/* Entry for the missing-object negative sample: it needs ghost_fn() from a
 * thin member whose backing .o is removed after the thin archive is built. */
#include <stdio.h>

int ghost_fn(void);

int main(void)
{
    printf("GHOST result=%d\n", ghost_fn());
    return 0;
}
