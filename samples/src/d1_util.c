/* Same basename "util.o" as d2/util.c, but a different directory and a
 * different global symbol. Both objects must survive packaging. */
int util_d1(void)
{
    return 1000;
}
