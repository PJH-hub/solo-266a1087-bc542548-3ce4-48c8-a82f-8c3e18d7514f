/* Member whose backing object is deleted after `ar rcT` records it, while
 * the GNU symbol index inside the thin archive still names ghost_fn. */
int ghost_fn(void)
{
    return 42;
}
