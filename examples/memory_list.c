/* 使用固定节点池构造链表，演示从内存读取和更新指针。
 * 输入最多四个字符。先输出入栈顺序，再反转链表并输出。
 */
#include "vm_stdio.h"

struct node {
    unsigned char value;
    struct node *next;
};

static struct node nodes[4];
static struct node *volatile head;

static void print_list(struct node *p) {
    while (p) {
        vm_putbyte(p->value);
        p = p->next;
    }
    vm_putbyte('\n');
}

int main_(void) {
    int count = 0;
    while (count < 4) {
        int ch = vm_getbyte();
        if (ch == 0 || ch == '\n' || ch == '\r') break;
        struct node *p = &nodes[count++];
        p->value = (unsigned char)ch;
        p->next = head;
        head = p;
    }
    printf("pushed: ");
    print_list(head);

    struct node *previous = 0;
    struct node *current = head;
    while (current) {
        struct node *next = current->next;
        current->next = previous;
        previous = current;
        current = next;
    }
    head = previous;
    printf("reversed: ");
    print_list(head);
    return 0;
}
