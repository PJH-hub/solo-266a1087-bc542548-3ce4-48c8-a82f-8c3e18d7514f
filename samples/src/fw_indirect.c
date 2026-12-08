/* Indirect-reference hub inside the thin archive.
 * fw_run() pulls in a three-level call chain AND two same-basename objects
 * that live in different directories. */
int chain_top(void);
int util_d1(void);
int util_d2(void);

int fw_run(void)
{
    int value = chain_top();   /* 111 = leaf(1) + mid(10) + top(100) */
    value += util_d1();        /* 1000 from obj/d1/util.o            */
    value += util_d2();        /* 2000 from obj/d2/util.o            */
    return value;              /* 3111                               */
}
